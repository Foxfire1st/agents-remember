"""Server, context, and install payload builders."""

from __future__ import annotations

from collections import Counter
from importlib import import_module
from typing import Any

from agents_remember.application.agent_binding import (
    TOOL_SERVER_NAME,
    read_agent_binding,
)
from agents_remember.application.context_packet import (
    ContextPacketRequest,
    build_context_packet,
    slim_context_packet,
)
from agents_remember.application.runtime.install import (
    RuntimeInstallRequest,
    open_user_settings_notice,
    run_runtime_install,
)
from agents_remember.application.task_scoped_mcp import (
    task_scoped_mcp_config_for_reader,
)
from agents_remember.kernel.agentic_settings import AgenticSettingsError, load_agentic_settings
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.kernel.primitives.tool_reports import write_tool_report
from agents_remember.models.core import ServingBuildPayload
from agents_remember.models.task_document_ref import TaskScopedReaderContext
from agents_remember.models.tools.tool_answer import (
    ENVELOPE_STRIPPED_FIELDS,
    RUNTIME_INSTALL_ANSWER_FIELDS,
    TOOL_ANSWER_SHORT_STRING_MAX,
)
from agents_remember.serving.build_currentness import build_currentness
from agents_remember.serving.server_registry import server_inventory

from .. import SERVER_NAME, SERVER_VERSION
from ..serving_way import registry_role, serving_way_payload
from .base import TRANSPORT, _tool_payload


def _unused_settings_keys(config: McpRuntimeConfig) -> list[str]:
    """The settings keys the files hold that are no longer read (MIK-R113 rule 4).

    The orchestration settings are read per use; when they cannot be read, the answer names
    the keys of the configuration it was started with and the refusal stays with the tool
    that needs those settings.
    """
    try:
        orchestration = load_agentic_settings(config.coordination_root).unused_keys
    except (AgenticSettingsError, OSError):
        orchestration = ()
    return [*config.unused_settings_keys, *orchestration]


_SERVER_INFO_RECENT_SERVERS_MAX = 5


def _compact_running_servers(servers: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize live server inventory inline while the full list stays in the tool log."""
    roles = Counter(str(server.get("role", "unknown")) for server in servers)
    stale_count = sum(
        1
        for server in servers
        if isinstance(server.get("currentness"), dict)
        and server["currentness"].get("state") == "stale"
    )
    ordered = sorted(
        servers,
        key=lambda server: (str(server.get("startedAt", "")), int(server.get("pid", 0))),
        reverse=True,
    )
    recent: list[dict[str, Any]] = []
    for server in ordered[:_SERVER_INFO_RECENT_SERVERS_MAX]:
        row: dict[str, Any] = {
            "pid": server["pid"],
            "role": server["role"],
            "startedAt": server["startedAt"],
        }
        if server.get("loadedDigest") is not None:
            row["loadedDigest"] = server["loadedDigest"]
        currentness = server.get("currentness")
        if isinstance(currentness, dict) and currentness.get("state") is not None:
            row["state"] = currentness["state"]
        recent.append(row)
    return {
        "count": len(servers),
        "staleCount": stale_count,
        "roles": dict(sorted(roles.items())),
        "recent": recent,
    }


def _server_info_answer(payload: dict[str, Any]) -> dict[str, Any]:
    """Project the inline server_info answer with a bounded runningServers summary."""
    answer = {
        key: value
        for key, value in payload.items()
        if key not in ENVELOPE_STRIPPED_FIELDS and value is not None
    }
    running_servers = payload.get("runningServers")
    if isinstance(running_servers, list):
        answer["runningServers"] = _compact_running_servers(running_servers)
    return answer


def server_info_payload(
    config: McpRuntimeConfig, serving_build: ServingBuildPayload
) -> dict[str, Any]:
    # A server that a role launch started for one agent says which agent and which AR work, and
    # the name under which that agent was given it: ``server`` is the package's own name, which
    # the agent's instructions use for another installation's server.
    binding = read_agent_binding()
    # The user's settings file or its folder, named only while it is open to writing, with
    # the user's two commands (MIK-R137 rule 5). The answer changes no mode and no byte.
    open_settings = open_user_settings_notice()
    currentness = build_currentness(config, inspect_checkout=True, role=registry_role())
    payload: dict[str, Any] = {
        "ok": True,
        "server": SERVER_NAME,
        "version": SERVER_VERSION,
        "transport": TRANSPORT,
        "configPath": config.config_path.as_posix(),
        "coordinationRoot": config.coordination_root.as_posix(),
        "workspaceRoot": config.workspace_root.as_posix(),
        "transcriptRoot": config.transcript_root.as_posix(),
        "allowedRepoIds": list(config.allowed_repo_ids),
        "unusedSettingsKeys": _unused_settings_keys(config),
        **(
            {"checkoutBinding": config.checkout_binding.as_payload()}
            if config.checkout_binding is not None
            else {}
        ),
        **({"openUserSettings": open_settings} if open_settings is not None else {}),
        "servingBuild": serving_build.model_dump(mode="json", exclude_none=True),
        "serving": serving_way_payload().model_dump(mode="json", exclude_none=True),
        "buildCurrentness": (
            currentness.model_dump(mode="json", exclude_none=True)
            if currentness is not None
            else None
        ),
        "runningServers": [
            server.model_dump(mode="json", exclude_none=True) for server in server_inventory(config)
        ],
        **(
            {"toolServer": TOOL_SERVER_NAME, "agentBinding": binding.as_report()}
            if binding is not None
            else {}
        ),
    }
    return _tool_payload("server_info", payload, answer=_server_info_answer(payload))


def context_packet_payload(
    config: McpRuntimeConfig,
    request: ContextPacketRequest,
    *,
    task_context: TaskScopedReaderContext | None = None,
    serving_build_commit: str | None = None,
) -> dict[str, Any]:
    """The agent's slim answer from one whole context packet (MIK-R109 rule 4).

    What leaves the server is the roots, the task, the action lines and
    the short values. The framework's log preserves the delivered answer
    behind it; the whole packet is rebuilt on demand through
    :func:`build_context_packet` (the dashboard and command line route),
    which carries every omitted policy fact.
    """

    scoped_config = task_scoped_mcp_config_for_reader(
        config,
        repository_id=request.repo_id,
        task_context=task_context,
    )
    full = build_context_packet(scoped_config, request)
    return _tool_payload(
        "context_packet",
        slim_context_packet(full, serving_build_commit=serving_build_commit),
    )


def runtime_install_payload(
    config: McpRuntimeConfig,
    request: RuntimeInstallRequest,
) -> dict[str, Any]:
    """Build the runtime-install payload for one run from that run's own request.

    The tool builds the request and hands it over unchanged, so the knobs the tool exposes and the
    fields the application entry point reads cannot drift apart. ``request.experiment`` is this
    run's own selection and the primary input for it; the ``AR_EXPERIMENT`` environment variable of
    the server process is the documented fallback for a short-lived CLI/developer run. The install
    payload names which one supplied the mode in its record's ``selectionSource``, so a long-lived
    server cannot leave an ambient switch behind unnoticed.
    """

    if request.reconcile_shared_held_stores:
        reconcile = import_module("agents_remember.cli.shared_held_store_reconciliation")
        full = run_runtime_install(
            config, request, reconcile_shared_stores=reconcile.reconcile_shared_held_stores
        )
    else:
        full = run_runtime_install(config, request)
    # A dry run is a preview and files nothing (rule 6); only an executed install files
    # its report, and only then does the answer carry the path.
    report_path = (
        None
        if request.dry_run
        else write_tool_report(
            config.coordination_root,
            "runtime_install",
            full,
            label="install",
        ).as_posix()
    )
    return _tool_payload(
        "runtime_install",
        compact_runtime_install_payload(full, report_path),
    )


def compact_runtime_install_payload(
    full: dict[str, Any], report_path: str | None
) -> dict[str, Any]:
    """Project the whole install result onto the row's final answer fields.

    Only the row's fields ride (``operation`` and any undeclared field stay
    in the whole result for the report and the log); messages keep the first
    five entries cut to the short-string bound each, with the rest counted
    into the report; the stores of removed parts keep their count, their size
    and the sentences that name the command, and the list of the stores stays
    in the report. ``log`` is attached by the response boundary.
    """
    compact = {key: value for key, value in full.items() if key in RUNTIME_INSTALL_ANSWER_FIELDS}
    messages = full.get("messages")
    if "messages" in full and isinstance(messages, list):
        kept = [message for message in messages[:5] if isinstance(message, str)]
        cut = [
            message
            if len(message) <= TOOL_ANSWER_SHORT_STRING_MAX
            else message[:TOOL_ANSWER_SHORT_STRING_MAX] + "…"
            for message in kept
        ]
        if len(messages) > 5:
            cut.append(f"... {len(messages) - 5} more in the report")
        compact["messages"] = cut
    stores = full.get("removedPartStores")
    if isinstance(stores, dict):
        compact["removedPartStores"] = {
            key: value for key, value in stores.items() if key != "stores"
        }
    reconciled = full.get("sharedHeldStores")
    if isinstance(reconciled, dict):
        compact["sharedHeldStores"] = {
            key: value for key, value in reconciled.items() if key != "stores"
        }
    if report_path is not None:
        compact["reportPath"] = report_path
    return compact
