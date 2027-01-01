"""HTTP integration tests for Dashboard Settings API, security, catalog, and launch round-trip."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
from argparse import Namespace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from _user_settings_guard import user_settings_path_for_write
from agents_remember.application.role_launch_context import RoleLaunchContext
from agents_remember.cli import dashboard, paseo_bridge, role_launch_routes
from agents_remember.cli.paseo_bridge import paseo_catalog_scope
from agents_remember.cli.paseo_catalog import LauncherCatalog, resolve_agent_selection
from agents_remember.cli.paseo_catalog_store import catalog_store_path, merge_catalog_parts
from agents_remember.cli.role_launch_defaults import host_free_role_defaults
from agents_remember.cli.settings.catalog import (
    PaseoSettingsHostAdapter,
    build_settings_catalog_response,
)
from agents_remember.cli.settings.routes import register_settings_routes
from agents_remember.errors import HostCallFailure
from agents_remember.kernel.primitives.runtime_config import (
    DashboardSettings,
    McpRuntimeConfig,
    RepositoryScope,
)
from agents_remember.models.host.port import host_port
from agents_remember.models.settings.ports import CatalogSnapshot, HostLiveness
from agents_remember.models.settings.requests import SettingsCatalogRequestDTO
from agents_remember.serving.app import ProjectionReplay, create_app
from agents_remember.serving.read_disconnect import CLIENT_CLOSED_REQUEST
from agents_remember.serving.write_guard import RefuseCrossOriginWrites, RefuseForeignHosts
from agents_remember_test_support.testing.waits import HANG_GUARD_SECONDS
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import Message
from test_paseo_bridge import started_runtime


def _sample_agents() -> tuple[dict[str, Any], ...]:
    return (
        {
            "id": "claude",
            "label": "Claude",
            "modelsKnown": True,
            "modesKnown": True,
            "models": [
                {
                    "id": "claude-opus",
                    "label": "Claude Opus",
                    "isDefault": True,
                    "efforts": [{"id": "high", "label": "High"}, {"id": "max", "label": "Max"}],
                    "features": [
                        {
                            "id": "service_tier",
                            "type": "choice",
                            "options": [{"id": "priority", "label": "Priority"}],
                        }
                    ],
                    "discovery": {
                        "efforts": {"source": "fresh"},
                        "features": {"source": "fresh"},
                        "serviceTiers": {"source": "fresh"},
                    },
                }
            ],
            "modes": [{"id": "default", "label": "Default"}],
        },
        {
            "id": "codex",
            "label": "Codex",
            "modelsKnown": True,
            "modesKnown": True,
            "models": [
                {
                    "id": "gpt-5",
                    "label": "GPT-5",
                    "isDefault": True,
                    "efforts": [
                        {"id": "medium", "label": "Medium"},
                        {"id": "high", "label": "High"},
                    ],
                    "features": [
                        {
                            "id": "service_tier",
                            "type": "choice",
                            "options": [
                                {"id": "fast", "label": "Fast"},
                                {"id": "flex", "label": "Flex"},
                            ],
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


class _FakeHostAdapter:
    def __init__(self, *, online: bool = True) -> None:
        self.online = online
        self.catalog_calls: list[tuple[bool, bool]] = []
        self.liveness_calls = 0

    def check_liveness(self, config: McpRuntimeConfig) -> HostLiveness:
        del config
        self.liveness_calls += 1
        if not self.online:
            return HostLiveness(online=False, detail="host daemon is not running")
        return HostLiveness(online=True, server_id="srv-live-1")

    def read_catalog(
        self,
        config: McpRuntimeConfig,
        *,
        saved_only: bool = False,
        refresh: bool = False,
    ) -> CatalogSnapshot:
        del config
        self.catalog_calls.append((saved_only, refresh))
        return CatalogSnapshot(
            agents=_sample_agents(),
            discovery={
                "source": "saved" if (saved_only or not self.online) else "fresh",
                "readAt": "2026-12-31T00:00:00Z",
            },
            origin="paseo:saved" if (saved_only or not self.online) else "paseo:live",
            role_profiles=(
                (
                    {
                        "id": "prof-worker",
                        "name": "worker",
                        "provider": "codex",
                        "model": "gpt-5",
                    },
                )
                if self.online and not saved_only
                else ()
            ),
            role_profiles_read_at="2026-12-31T00:00:00Z"
            if self.online and not saved_only
            else None,
            host_online=self.online and not saved_only,
        )

    def read_model_options(
        self, config: McpRuntimeConfig, agent_id: str, model_id: str
    ) -> dict[str, Any] | None:
        del config
        if not self.online:
            return None
        for agent in _sample_agents():
            if agent["id"] == agent_id:
                for model in agent["models"]:
                    if model["id"] == model_id:
                        return {
                            "agentId": agent_id,
                            "modelId": model_id,
                            "features": model["features"],
                            "discovery": model["discovery"],
                        }
        return None

    def read_role_profiles(
        self, config: McpRuntimeConfig
    ) -> tuple[tuple[dict[str, Any], ...], str | None]:
        del config
        if not self.online:
            return (), None
        return (
            ({"id": "prof-worker", "name": "worker", "provider": "codex", "model": "gpt-5"},),
            "2026-12-31T00:00:00Z",
        )


@pytest.fixture(autouse=True)
def _isolated_state_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", (tmp_path / "xdg-state").as_posix())


def _runtime_config(tmp_path: Path) -> McpRuntimeConfig:
    coord = tmp_path / "coordination"
    coord.mkdir(parents=True, exist_ok=True)
    repo_root = tmp_path / "projects" / "demo-repo"
    (repo_root / "system").mkdir(parents=True, exist_ok=True)
    (repo_root / "system" / "settings.json").write_text(
        json.dumps({"orchestration": {"roles": {"reviewer": {"effort": "high"}}}}),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "mcp" / "agents-remember-settings.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "coordinationRoot": coord.as_posix(),
                "workspaceRoot": (tmp_path / "projects").as_posix(),
                "repositories": {"demo-repo": {"path": repo_root.as_posix()}},
                "dashboard": {"autoStart": False, "port": 9123},
                "paseoRuntime": {
                    "installPrefix": "/opt/paseo",
                    "home": "/var/lib/paseo",
                    "listen": "127.0.0.1:6767",
                    "embed": [
                        {
                            "dashboardOrigin": "http://127.0.0.1:9123",
                            "frameBaseUrl": "http://127.0.0.1:6767/ui",
                        }
                    ],
                    "providers": {
                        "codex": {
                            "command": "/secret/bin/codex --token=SUPER-SECRET-CMD",
                            "headers": {"Authorization": "Bearer SUPER-SECRET-HEADER"},
                            "env": {
                                "OPENAI_API_KEY": "sk-SUPER-SECRET-API-KEY-VALUE",
                                "CUSTOM_SECRET": "TOP-SECRET-ENV-VALUE",
                            },
                        }
                    },
                    "internalSecret": "NEVER-EXPOSE-ME",
                },
                "undocumentedSecret": "ALSO-NEVER-EXPOSE",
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
        repositories={"demo-repo": RepositoryScope(repo_id="demo-repo", path=repo_root)},
    )


def _guarded_app(config: McpRuntimeConfig, adapter: _FakeHostAdapter) -> FastAPI:
    app = FastAPI()
    app.add_middleware(RefuseCrossOriginWrites)
    app.add_middleware(RefuseForeignHosts)
    register_settings_routes(app, config, host_adapter=adapter)
    return app


def _same_origin_headers(token: str | None = None) -> dict[str, str]:
    headers = {
        "Host": "127.0.0.1:9123",
        "Origin": "http://127.0.0.1:9123",
        "Sec-Fetch-Site": "same-origin",
        "Content-Type": "application/json",
    }
    if token is not None:
        headers["X-AR-Settings-Token"] = token
    return headers


def _unlock_if_exists(folder: Path) -> None:
    if folder.exists() and not folder.is_symlink():
        os.chmod(folder, 0o700)
        for child in folder.iterdir():
            if child.is_file() and not child.is_symlink():
                os.chmod(child, 0o600)


def test_http_security_guards_token_issuance_redaction_and_repo_provenance(
    tmp_path: Path,
) -> None:
    config = _runtime_config(tmp_path)
    adapter = _FakeHostAdapter(online=True)
    client = TestClient(_guarded_app(config, adapter), base_url="http://127.0.0.1:9123")

    # Foreign Host is rejected by RefuseForeignHosts.
    foreign_host = client.get("/api/settings/state", headers={"Host": "evil.example:9123"})
    assert foreign_host.status_code == 403

    # Headerless GET gets state with writeToken=None and Cache-Control: no-store.
    no_origin_state = client.get("/api/settings/state")
    assert no_origin_state.status_code == 200
    assert no_origin_state.headers.get("cache-control") == "no-store"
    assert no_origin_state.json()["writeToken"] is None

    # Allowlist redaction: zero secrets anywhere in /api/settings/state.
    raw_state_text = no_origin_state.text
    for secret in (
        "SUPER-SECRET-CMD",
        "SUPER-SECRET-HEADER",
        "sk-SUPER-SECRET-API-KEY-VALUE",
        "TOP-SECRET-ENV-VALUE",
        "NEVER-EXPOSE-ME",
        "ALSO-NEVER-EXPOSE",
    ):
        assert secret not in raw_state_text
    app_settings = no_origin_state.json()["appSettings"]
    assert app_settings["redacted"] is True
    assert app_settings["paseoRuntime"]["providers"]["codex"] == {
        "envKeys": ["CUSTOM_SECRET", "OPENAI_API_KEY"],
        "redacted": True,
    }

    # Unknown repo id is rejected (400); configured repo returns provenance.
    bad_repo = client.get("/api/settings/state?repo=not-configured")
    assert bad_repo.status_code == 400
    assert bad_repo.json()["code"] == "unknown-repository"

    # Positive same-origin GET mints runtime writeToken and reports repo + host provenance.
    so_state = client.get(
        "/api/settings/state?repo=demo-repo",
        headers={"Origin": "http://127.0.0.1:9123", "Sec-Fetch-Site": "same-origin"},
    )
    assert so_state.status_code == 200
    data = so_state.json()
    token = data["writeToken"]
    assert isinstance(token, str) and len(token) >= 32
    assert (
        data["provenance"]["repoOverrides"]["fields"]["orchestration.roles.reviewer.effort"]
        == "high"
    )
    assert data["provenance"]["hostProfiles"]["roles"]["worker"]["profileId"] == "prof-worker"

    # POST /api/settings/user guard matrix.
    payload = {"expectedEtag": None, "operations": []}
    # Missing Origin/Sec-Fetch-Site -> 403.
    assert client.post("/api/settings/user", json=payload).status_code == 403
    # Origin: null -> 403.
    assert (
        client.post(
            "/api/settings/user",
            json=payload,
            headers={"Origin": "null", "X-AR-Settings-Token": token},
        ).status_code
        == 403
    )
    # Cross-site Sec-Fetch-Site -> 403.
    assert (
        client.post(
            "/api/settings/user",
            json=payload,
            headers={
                "Origin": "http://evil.example",
                "Sec-Fetch-Site": "cross-site",
                "X-AR-Settings-Token": token,
            },
        ).status_code
        == 403
    )
    # Missing or wrong token -> 403.
    assert (
        client.post(
            "/api/settings/user",
            json=payload,
            headers=_same_origin_headers(token="wrong-token"),
        ).status_code
        == 403
    )
    # Non-JSON Content-Type -> 415.
    non_json_headers = {**_same_origin_headers(token), "Content-Type": "text/plain"}
    assert (
        client.post("/api/settings/user", content=b"{}", headers=non_json_headers).status_code
        == 415
    )
    # Oversized body (>256 KiB) -> 413.
    oversized = b'{"expectedEtag":null,"operations":[],"pad":"' + (b"a" * (260 * 1024)) + b'"}'
    assert (
        client.post(
            "/api/settings/user",
            content=oversized,
            headers=_same_origin_headers(token),
        ).status_code
        == 413
    )


def test_host_offline_server_gate_refuses_save_before_any_chmod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _runtime_config(tmp_path)
    target = user_settings_path_for_write()
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = b'{"orchestration": {"roleMessageLimit": 1000}}\n'
    target.write_bytes(raw)
    os.chmod(target, 0o444)
    os.chmod(target.parent, 0o555)
    etag = hashlib.sha256(raw).hexdigest()

    adapter = _FakeHostAdapter(online=False)
    client = TestClient(_guarded_app(config, adapter), base_url="http://127.0.0.1:9123")
    state = client.get(
        "/api/settings/state",
        headers={"Origin": "http://127.0.0.1:9123", "Sec-Fetch-Site": "same-origin"},
    ).json()
    assert state["hostOnline"] is False
    token = state["writeToken"]

    chmod_calls: list[Any] = []
    monkeypatch.setattr(os, "chmod", lambda *a, **k: chmod_calls.append(a))
    monkeypatch.setattr(os, "fchmod", lambda *a, **k: chmod_calls.append(a))
    try:
        reply = client.post(
            "/api/settings/user",
            json={
                "expectedEtag": etag,
                "operations": [
                    {"op": "set", "path": ["orchestration", "roleMessageLimit"], "value": 1500}
                ],
            },
            headers=_same_origin_headers(token),
        )
        assert reply.status_code == 503
        assert reply.json()["code"] == "settings-host-offline"
        assert chmod_calls == []
        assert target.read_bytes() == raw
    finally:
        monkeypatch.undo()
        _unlock_if_exists(target.parent)


def test_simulation_and_replay_modes_never_mount_settings_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _runtime_config(tmp_path)
    # 1. Direct create_app(..., replay=...) excludes /api/settings/*.
    replay_app = create_app(
        config,
        replay=ProjectionReplay(now=lambda: datetime(2026, 12, 31, tzinfo=UTC)),
        collaborators=dashboard.serving_collaborators(config),
    )
    replay_client = TestClient(replay_app, base_url="http://127.0.0.1:9123")
    assert replay_client.get("/api/settings/state").status_code == 404
    assert replay_client.post("/api/settings/user", json={}).status_code == 404

    # 2. dashboard._build_app with --sim omits settings routes while live _build_app mounts them.
    sim_stub = Namespace(
        config=config,
        clock=Namespace(now=lambda: datetime(2026, 12, 31, tzinfo=UTC)),
        feeder=Namespace(feed=lambda _now: None),
        cleanup=lambda: None,
    )
    monkeypatch.setattr(dashboard, "build_sim", lambda *_a, **_k: sim_stub)
    sim_args = Namespace(sim="demo", sim_speed="1", interval=1.0, heartbeat=None)
    live_args = Namespace(sim=None, sim_speed="1", interval=1.0, heartbeat=None)
    sim_built = dashboard._build_app(sim_args, config)
    live_built = dashboard._build_app(live_args, config)
    assert sim_built is not None and live_built is not None
    sim_paths = {getattr(route, "path", "") for route in sim_built.app.routes}
    live_paths = {getattr(route, "path", "") for route in live_built.app.routes}
    assert "/api/settings/state" not in sim_paths
    assert "/api/settings/user" not in sim_paths
    assert "/api/settings/state" in live_paths
    assert "/api/settings/catalog" in live_paths
    assert "/api/settings/user/validate" in live_paths
    assert "/api/settings/user" in live_paths


def test_catalog_validation_policy_and_dependent_clears(tmp_path: Path) -> None:
    config = _runtime_config(tmp_path)
    target = user_settings_path_for_write()
    target.parent.mkdir(parents=True, exist_ok=True)
    # Pre-save an untouched unlisted legacy model on reviewer + a claude worker row.
    initial = {
        "orchestration": {
            "roles": {
                "reviewer": {"harness": "codex", "model": "legacy-unlisted-model"},
                "worker": {
                    "harness": "claude",
                    "model": "claude-opus",
                    "effort": "max",
                    "serviceTier": "priority",
                },
            }
        }
    }
    raw = (json.dumps(initial, indent=2) + "\n").encode("utf-8")
    target.write_bytes(raw)
    etag = hashlib.sha256(raw).hexdigest()

    adapter = _FakeHostAdapter(online=True)
    client = TestClient(_guarded_app(config, adapter), base_url="http://127.0.0.1:9123")

    # 1. Editing an unrelated field preserves untouched unlisted model as non-blocking warning,
    #    and custom mode passthrough is also a non-blocking warning.
    warn_res = client.post(
        "/api/settings/user/validate",
        json={
            "expectedEtag": etag,
            "operations": [
                {
                    "op": "set",
                    "path": ["orchestration", "roles", "worker", "mode"],
                    "value": "custom-mode",
                }
            ],
        },
        headers=_same_origin_headers(),
    )
    assert warn_res.status_code == 200
    body = warn_res.json()
    assert body["valid"] is True
    assert body["catalogErrors"] == []
    warning_codes = {item["code"] for item in body["catalogWarnings"]}
    assert "model-not-offered" in warning_codes
    assert "mode-unlisted-passthrough" in warning_codes

    # 2. Newly setting an unlisted model is refused (no bypass).
    bad_model = client.post(
        "/api/settings/user/validate",
        json={
            "expectedEtag": etag,
            "operations": [
                {
                    "op": "set",
                    "path": ["orchestration", "roles", "worker", "model"],
                    "value": "nonexistent",
                }
            ],
        },
        headers=_same_origin_headers(),
    ).json()
    assert bad_model["valid"] is False
    assert any(err["code"] == "model-not-offered" for err in bad_model["catalogErrors"])

    # 3. Switching worker harness from claude -> codex emits dependentClears for incompatible fields.
    switched = client.post(
        "/api/settings/user/validate",
        json={
            "expectedEtag": etag,
            "operations": [
                {
                    "op": "set",
                    "path": ["orchestration", "roles", "worker", "harness"],
                    "value": "codex",
                }
            ],
        },
        headers=_same_origin_headers(),
    ).json()
    assert switched["valid"] is False
    clear_paths = {item["path"] for item in switched["dependentClears"]}
    assert {
        "orchestration.roles.worker.model",
        "orchestration.roles.worker.effort",
        "orchestration.roles.worker.serviceTier",
    } <= clear_paths

    # 4. Catalog endpoint honors savedOnly, selected model options, and busy dispatch lock.
    saved_cat = client.post("/api/settings/catalog", json={"savedOnly": True}).json()
    assert saved_cat["hostOnline"] is False
    assert adapter.catalog_calls[-1] == (True, False)

    selected_cat = client.post(
        "/api/settings/catalog",
        json={"agentId": "codex", "modelId": "gpt-5"},
    ).json()
    assert selected_cat["modelOptions"]["modelId"] == "gpt-5"

    assert role_launch_routes._DISPATCH_LOCK.acquire(blocking=False)
    try:
        busy = client.post("/api/settings/catalog", json={"savedOnly": False})
        assert busy.status_code == 409
        assert busy.json()["launchInProgress"] is True
        assert busy.headers.get("cache-control") == "no-store"
    finally:
        role_launch_routes._DISPATCH_LOCK.release()


def test_catalog_endpoint_disconnect_cancels_and_reaps_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = started_runtime(tmp_path)
    node = tmp_path / "stall-bridge"
    node.write_text(
        f"""#!{os.sys.executable}
import json, os, sys, time
from pathlib import Path

root = Path(__file__).parent
reply = {{"providers": [{{"id": "codex", "models": [{{"id": "gpt-5"}}]}}], "readAt": "2026-12-31T00:00:00+00:00"}}
print(json.dumps(reply), flush=True)
(root / "bridge-pid").write_text(str(os.getpid()), encoding="utf-8")
time.sleep(5)
(root / "bridge-finished").touch()
""",
        encoding="utf-8",
    )
    node.chmod(0o755)
    monkeypatch.setattr(paseo_bridge, "communication_node", lambda *_: node)
    saved = catalog_store_path(paseo_bridge.require_bridge_runtime(config).home)
    merge_catalog_parts(
        saved,
        paseo_catalog_scope(config),
        {"providers": [], "readAt": "2026-12-30T00:00:00+00:00"},
        None,
    )
    before = saved.read_bytes()

    app = FastAPI()
    register_settings_routes(app, config)
    pid_file = tmp_path / "bridge-pid"

    async def drive_disconnect() -> tuple[int, bytes]:
        sent: list[Message] = []
        sent_req = False

        async def receive() -> Message:
            nonlocal sent_req
            if sent_req:
                if pid_file.exists() and pid_file.read_text(encoding="utf-8"):
                    return {"type": "http.disconnect"}
                await asyncio.sleep(0)
                return {"type": "http.request", "body": b"", "more_body": False}
            sent_req = True
            return {"type": "http.request", "body": b'{"savedOnly":false}', "more_body": False}

        async def send(message: Message) -> None:
            sent.append(message)

        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/settings/catalog",
            "raw_path": b"/api/settings/catalog",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "server": ("127.0.0.1", 9123),
            "client": ("127.0.0.1", 50000),
        }
        await asyncio.wait_for(app(scope, receive, send), timeout=HANG_GUARD_SECONDS)
        status = next(m["status"] for m in sent if m["type"] == "http.response.start")
        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        return status, body

    status, body = asyncio.run(drive_disconnect())
    assert (status, body) == (CLIENT_CLOSED_REQUEST, b"")
    pid = int(pid_file.read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not (tmp_path / "bridge-finished").exists()
    assert saved.read_bytes() == before


def test_save_to_next_role_launch_resolution_round_trip(tmp_path: Path) -> None:
    config = _runtime_config(tmp_path)
    target = user_settings_path_for_write()
    target.parent.mkdir(parents=True, exist_ok=True)
    initial = {
        "$comment": "preserved comment",
        "orchestration": {
            "gateDelegation": {"policy": "all-human"},
            "roles": {"worker": {"harness": "claude", "model": "claude-opus", "effort": "high"}},
        },
    }
    raw = (json.dumps(initial, indent=2) + "\n").encode("utf-8")
    target.write_bytes(raw)
    os.chmod(target, 0o444)
    os.chmod(target.parent, 0o555)

    adapter = _FakeHostAdapter(online=True)
    client = TestClient(_guarded_app(config, adapter), base_url="http://127.0.0.1:9123")
    try:
        state = client.get(
            "/api/settings/state",
            headers={"Origin": "http://127.0.0.1:9123", "Sec-Fetch-Site": "same-origin"},
        ).json()
        assert state["preservedDeferredKeys"] == ["orchestration.gateDelegation"]
        token = state["writeToken"]
        etag = state["etag"]

        saved = client.post(
            "/api/settings/user",
            json={
                "expectedEtag": etag,
                "operations": [
                    {
                        "op": "set",
                        "path": ["orchestration", "roles", "worker", "harness"],
                        "value": "codex",
                    },
                    {
                        "op": "set",
                        "path": ["orchestration", "roles", "worker", "model"],
                        "value": "gpt-5",
                    },
                    {
                        "op": "set",
                        "path": ["orchestration", "roles", "worker", "effort"],
                        "value": "high",
                    },
                    {
                        "op": "set",
                        "path": ["orchestration", "roles", "worker", "serviceTier"],
                        "value": "fast",
                    },
                ],
            },
            headers=_same_origin_headers(token),
        )
        assert saved.status_code == 200
        save_body = saved.json()
        assert save_body["saved"] is True
        assert save_body["protectionRestoreError"] is None
        assert stat.S_IMODE(target.parent.stat().st_mode) == 0o555
        assert stat.S_IMODE(target.stat().st_mode) == 0o444

        # Next role launch resolution immediately observes the newly saved choices without restart.
        context = RoleLaunchContext(
            role="worker", sprint=None, master=None, task=None, effective_task=None
        )
        defaults, harness_order = host_free_role_defaults(config, context)
        catalog = LauncherCatalog(
            origin="paseo:round-trip",
            agents=_sample_agents(),
            discovery={"source": "fresh", "readAt": "2026-12-31T00:00:00Z"},
        )
        agent_id, options = resolve_agent_selection(
            config, defaults, harness_order, None, catalog=catalog
        )
        assert agent_id == "codex"
        assert options["model"] == "gpt-5"
        assert options["effort"] == "high"
        assert options["featureValues"]["service_tier"] == "fast"
        assert json.loads(target.read_text(encoding="utf-8"))["$comment"] == "preserved comment"

        # Stale etag on subsequent save returns 409 with fresh state payload.
        stale = client.post(
            "/api/settings/user",
            json={
                "expectedEtag": etag,
                "operations": [
                    {"op": "set", "path": ["orchestration", "roleMessageLimit"], "value": 1200}
                ],
            },
            headers=_same_origin_headers(token),
        )
        assert stale.status_code == 409
        stale_body = stale.json()
        assert stale_body["code"] == "settings-modified-externally"
        assert stale_body["state"]["etag"] == save_body["etag"]
    finally:
        _unlock_if_exists(target.parent)


def test_real_paseo_adapter_saved_only_filtering_offline_and_host_seat_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = started_runtime(tmp_path)
    saved = catalog_store_path(paseo_bridge.require_bridge_runtime(config).home)
    merge_catalog_parts(
        saved,
        paseo_catalog_scope(config),
        {
            "providers": [
                {"id": "codex", "models": [{"id": "gpt-5"}]},
                {"id": "antigravity", "models": [{"id": "ag-1"}]},
                {"id": "ar-curator-observer", "models": [{"id": "obs-1"}]},
            ],
            "readAt": "2026-12-31T00:00:00+00:00",
        },
        None,
    )
    user_target = user_settings_path_for_write()
    user_target.parent.mkdir(parents=True, exist_ok=True)
    user_target.write_text(
        json.dumps(
            {
                "orchestration": {
                    "curatorPipeline": {
                        "defaultProfile": "local",
                        "profiles": {
                            "local": {
                                "kind": "openai_compatible",
                                "baseUrl": "http://127.0.0.1:8080/v1",
                                "model": "qwen",
                                "maxContext": 65536,
                                "maxTokens": 8192,
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    # savedOnly: true makes zero host bridge calls, filters unoffered providers, appends curator-pipeline.
    def fail_bridge(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("savedOnly must never contact the host bridge")

    monkeypatch.setattr(paseo_bridge, "communication_node", fail_bridge)
    adapter = PaseoSettingsHostAdapter()
    saved_reply = build_settings_catalog_response(
        config, adapter, SettingsCatalogRequestDTO(savedOnly=True)
    )
    agent_ids = [agent["id"] for agent in saved_reply.agents]
    assert "codex" in agent_ids
    assert "antigravity" not in agent_ids
    assert "ar-curator-observer" not in agent_ids
    assert "curator-pipeline" in agent_ids
    assert saved_reply.host_online is False

    # HostCallFailure on live liveness and catalog degrades cleanly without crashing.
    port = host_port()
    monkeypatch.setattr(
        port,
        "runtime_server_id",
        lambda _cfg: (_ for _ in ()).throw(HostCallFailure("host_offline", "host down")),
    )
    liveness = adapter.check_liveness(config)
    assert liveness.online is False
    assert "host down" in (liveness.detail or "")

    monkeypatch.setattr(
        port,
        "read_catalog",
        lambda *_a, **_k: (_ for _ in ()).throw(HostCallFailure("host_offline", "bridge offline")),
    )
    fallback = adapter.read_catalog(config, saved_only=False, refresh=True)
    assert fallback.host_online is False
    assert fallback.error == "bridge offline"
    assert [a["id"] for a in fallback.agents] == ["codex"]

    # Candidate host_seat exclusion is evaluated against candidate doc (unsupported harness refused).
    client = TestClient(
        _guarded_app(config, _FakeHostAdapter(online=True)),
        base_url="http://127.0.0.1:9123",
    )
    current_etag = hashlib.sha256(user_target.read_bytes()).hexdigest()
    bad_seat = client.post(
        "/api/settings/user/validate",
        json={
            "expectedEtag": current_etag,
            "operations": [
                {
                    "op": "set",
                    "path": ["orchestration", "curatorPipeline", "profiles", "bad-seat"],
                    "value": {
                        "kind": "host_seat",
                        "harness": "codex",
                        "model": "gpt-5",
                        "maxContext": 128000,
                        "maxTokens": 8192,
                    },
                }
            ],
        },
        headers=_same_origin_headers(),
    ).json()
    assert bad_seat["valid"] is False
    assert any(err["code"] == "host-seat-exclusion-refused" for err in bad_seat["fieldErrors"])


def test_chunked_stream_body_over_256kib_is_refused_with_413(tmp_path: Path) -> None:
    config = _runtime_config(tmp_path)
    app = _guarded_app(config, _FakeHostAdapter(online=True))
    token = app.state.settings_ui_token

    async def send_chunked_oversized() -> int:
        sent: list[Message] = []
        chunks = [
            b'{"expectedEtag":null,"operations":[],"x":"',
            b"a" * (140 * 1024),
            b"b" * (140 * 1024),
            b'"}',
        ]
        idx = 0

        async def receive() -> Message:
            nonlocal idx
            if idx < len(chunks):
                chunk = chunks[idx]
                idx += 1
                return {"type": "http.request", "body": chunk, "more_body": idx < len(chunks)}
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            sent.append(message)

        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/settings/user",
            "raw_path": b"/api/settings/user",
            "query_string": b"",
            "headers": [
                (b"host", b"127.0.0.1:9123"),
                (b"origin", b"http://127.0.0.1:9123"),
                (b"sec-fetch-site", b"same-origin"),
                (b"content-type", b"application/json"),
                (b"x-ar-settings-token", token.encode("latin-1")),
            ],
            "server": ("127.0.0.1", 9123),
            "client": ("127.0.0.1", 50001),
        }
        await app(scope, receive, send)
        return int(next(m["status"] for m in sent if m["type"] == "http.response.start"))

    assert asyncio.run(send_chunked_oversized()) == 413
