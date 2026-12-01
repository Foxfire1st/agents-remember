"""The Paseo catalogue reads: one bridge question per operation, laid over the saved last answer.

The launcher catalogue asks the bridge once per operation; a part the host did not answer keeps
its durable last successful answer, and the configuration that answer carries serves the same
operation's role-profile and daemon-configuration reads. The public provider rows are rendered by
the catalogue's own row readers, so a fresh and a saved answer read the same way.
"""

from __future__ import annotations

from typing import Any

from agents_remember.cli import paseo_catalog, paseo_catalog_features
from agents_remember.cli.paseo_bridge import (
    PaseoBridgeFailure,
    bridge_call,
    operation_role_profiles,
    paseo_catalog_scope,
    record_operation_daemon_config,
    require_bridge_runtime,
)
from agents_remember.cli.paseo_catalog_store import (
    catalog_store_path,
    merge_catalog_parts,
    saved_catalog_parts,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.kernel.read_cancellation import raise_if_read_cancelled
from agents_remember.models.host.port import CatalogAnswer, RoleProfiles


def read_catalog(
    config: McpRuntimeConfig, scope: tuple[str, ...], *, refresh: bool
) -> CatalogAnswer:
    """Ask the host for the catalogue metadata now; unanswered parts keep their saved answer."""

    runtime = require_bridge_runtime(config)
    error = None
    try:
        reply = bridge_call(
            config,
            "catalog",
            {
                "cwd": config.workspace_root.as_posix(),
                **({"refresh": True} if refresh else {}),
                "mode": "metadata",
            },
        )
    except PaseoBridgeFailure as failure:
        reply, error = None, str(failure)
    raise_if_read_cancelled()
    record_operation_daemon_config(scope, reply, error)
    merged = merge_catalog_parts(catalog_store_path(runtime.home), scope, reply, error)
    return _answer(merged)


def read_saved_catalog(config: McpRuntimeConfig) -> CatalogAnswer:
    """The saved catalogue of the configured host, read without asking the host or writing."""

    runtime = require_bridge_runtime(config)
    return _answer(
        saved_catalog_parts(catalog_store_path(runtime.home), paseo_catalog_scope(config))
    )


def question_features(
    config: McpRuntimeConfig, target: tuple[str, str], scope: tuple[str, ...]
) -> dict[str, Any]:
    """Ask the host for one model's selected options, merged over its saved last answer."""

    return paseo_catalog_features._question_features(config, target, scope, bridge_call)


def read_role_profiles(config: McpRuntimeConfig) -> RoleProfiles:
    """The host's agent profiles, from this operation's configuration answer or one profile read."""

    reply = operation_role_profiles(config)
    if reply is None:
        reply = bridge_call(config, "role-profiles", {})
    profiles = reply.get("profiles")
    if not isinstance(profiles, list):
        raise paseo_catalog._unreadable_catalog()
    return RoleProfiles(profiles=profiles, read_at=reply.get("readAt"))


def _answer(parts: dict[str, Any]) -> CatalogAnswer:
    return CatalogAnswer(
        agents=paseo_catalog._agents_from_reply(parts),
        without_tool_servers=paseo_catalog._providers_without_tool_servers(parts),
        discovery=parts["catalogDiscovery"],
    )
