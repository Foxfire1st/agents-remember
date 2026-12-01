"""The AR half of an explainer seat's launch: its settings role, its tool server and its record.

The agent host creates the seat (:mod:`agents_remember.cli.paseo_explainer_host`), and asks this
module, through an :class:`~agents_remember.models.host.port.ExplainerSeatSupply`, for what AR
owns. That is the settings role's harness choices, the bound task server with the launch
environment that names the seat and its workspace, and the provenance record beside the seat's
instructions. The host's own seat marker reaches this module as a name the host gives, so the
launch words stay in one place without this module naming any host.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard, cast

from agents_remember.application.agent_binding import TOOL_SERVER_NAME
from agents_remember.canvas.explainer_binding import (
    EXPLAINER_BINDING_ENV,
    EXPLAINER_CAPABILITY,
    EXPLAINER_SURFACE,
    EXPLAINER_WORKSPACE_ENV,
    validate_explainer_binding,
)
from agents_remember.canvas.explainer_browser import PLAYWRIGHT_ENV
from agents_remember.canvas.explainer_browser import module_file as browser_dependency
from agents_remember.canvas.explainer_errors import ExplainerRefused
from agents_remember.canvas.explainer_paths import publish_seat_provenance, read_seat_provenance
from agents_remember.cli.paseo_catalog import LaunchSelectionRefused
from agents_remember.cli.paseo_catalog import settings_role_launch as qualified_launch
from agents_remember.cli.paseo_launch import (
    PLANNED_SERVING,
    launching_source_root,
    planned_serving,
    tool_server_definition,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import (
    ExplainerLaunchRequest,
    ExplainerSeatSupply,
    LaunchSelection,
    ToolServerSpec,
)

__all__ = ["browser_module", "explainer_seat_supply", "launch_environment"]


@dataclass(frozen=True)
class _ExplainerServerBinding:
    """Adapter supplying the explainer's seat and launch environment to :func:`tool_server_definition`.

    The explainer seat has no binding of the ordinary kind; its agent id is the identity under
    which its forwarders find its one server.
    """

    agent_id: str
    env: dict[str, str]

    def environment(self) -> dict[str, str]:
        return dict(self.env)


def launch_environment(
    *,
    seat_marker: str,
    agent_id: str,
    workspace: Path,
    binding: Mapping[str, Any],
    coordination_root: Path | None = None,
) -> dict[str, str]:
    """The one launch environment this capability produces: both launch words, always.

    ``seat_marker`` is the host's name for the entry that carries the seat id; it comes first, so
    a refusal lists the empty words in the order the launch writes them.
    """

    env = {
        seat_marker: agent_id,
        EXPLAINER_WORKSPACE_ENV: str(workspace),
        EXPLAINER_BINDING_ENV: json.dumps(binding),
    }
    # The browser the seat's publish step loads the page in. The launch environment is built here and
    # nowhere else, so a host that has the module must hand it on: without this the seat's tool server
    # never sees the variable, `render` refuses for want of a browser nobody withheld, and no page is
    # ever published (the revision stays the previous generation's, silently).
    playwright = browser_module()
    if playwright:
        env[PLAYWRIGHT_ENV] = playwright
    missing = [name for name, value in env.items() if not str(value).strip()]
    if missing:
        raise ExplainerRefused(
            "explainer-launch-incomplete",
            f"an explainer launch writes every launch word; {', '.join(missing)} would be empty",
        )
    if workspace.is_dir():
        validate_explainer_binding(binding, coordination_root=coordination_root)
    return env


def browser_module() -> str | None:
    """The browser module this installation can hand a seat, or ``None`` when it has none.

    A seat's publish step loads the page in Chromium through a node script that imports
    ``AR_PLAYWRIGHT``. Inheriting the variable is not enough — the host that launches the seat may be
    started without it, and then the seat reaches ``render`` blind: the load refuses, nothing is
    published, and the previous generation's page stays on screen as if it were current. So the
    module is found here, from this installation's own tree, and handed on: the module the product
    fetched into its data folder, else the dashboard's ``node_modules`` of a checkout, whose
    ``scripts/`` proof script names the same file.
    """

    from_env = os.environ.get(PLAYWRIGHT_ENV)
    if from_env:
        return from_env
    fetched = browser_dependency()
    if fetched is not None:
        return fetched.as_posix()
    source = launching_source_root()
    for root in source.parents:
        candidate = root / "dashboard" / "node_modules" / "playwright" / "index.js"
        if candidate.is_file():
            return candidate.as_posix()
    return None


def _selection(config: McpRuntimeConfig, repository_id: str) -> LaunchSelection:
    """The settings role's choices for one repository, or the page's named refusal."""

    try:
        provider, options = qualified_launch(config, repository_id)
    except LaunchSelectionRefused as refused:
        # A role setting the runtime cannot honour is the page's answer to name, not a traceback:
        # every explainer route hands the page a refusal and never an internal error.
        raise ExplainerRefused("explainer-seat-config", str(refused)) from refused
    return LaunchSelection(
        provider=provider,
        model=options.get("model"),
        effort=options.get("effort"),
        mode=options.get("mode"),
        feature_values=options.get("featureValues") or {},
        choices=options.get("choices") or {},
        extra_args=options.get("extraArgs") or {},
    )


def _tool_server(config: McpRuntimeConfig, request: ExplainerLaunchRequest) -> ToolServerSpec:
    """The seat's bound task server, after its launch binding is checked against its workspace."""

    named = request.labels
    binding = {
        "capability": EXPLAINER_CAPABILITY,
        "agent": request.agent_id,
        "request": str(named.get("ar.request") or f"create:{request.agent_id}"),
        "repository": str(named.get("ar.repository") or ""),
        "task": str(named.get("ar.task") or ""),
        "leaf": request.workspace.name,
        "workspace": str(request.workspace),
        "generation": int(str(named.get("ar.explainer-generation") or 1)),
        "seat": request.agent_id,
    }
    env = launch_environment(
        seat_marker=request.seat_marker,
        agent_id=request.agent_id,
        workspace=request.workspace,
        binding=binding,
        coordination_root=config.coordination_root,
    )
    server = tool_server_definition(
        config.config_path, cast("Any", _ExplainerServerBinding(request.agent_id, env))
    )
    return ToolServerSpec(
        name=TOOL_SERVER_NAME,
        command=server["command"],
        args=tuple(server["args"]),
        env=server["env"],
        source_root=launching_source_root(),
        preapproved_tools=EXPLAINER_SURFACE,
    )


_NO_CREATION_RECORD = (
    "the host already held this seat and reports no tool-server definition, and no provenance "
    "of the seat's creation names its command"
)
_NOT_THIS_PRODUCTS_COMMAND = (
    "the seat's creation recorded a command that is neither this product's forwarder nor its "
    "plain server"
)


def _is_command(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and bool(value) and all(isinstance(part, str) for part in value)


def _creation_tool_server(record: Mapping[str, object] | None) -> Mapping[str, Any] | None:
    """The tool server a seat's record names with the command it was created with, if it does.

    A record the host holds in memory can be a cancel's or a resume's state of a seat it did not
    create (the seat's id and a flag), with no tool server in it: that record names no command.
    """

    created = (record or {}).get("toolServer")
    if isinstance(created, Mapping) and _is_command(created.get("command")):
        return created
    return None


def _created_tool_server(spec: ToolServerSpec) -> dict[str, object]:
    """The tool server of a seat this call created: the definition it was created with."""

    return {
        "name": spec.name,
        "plannedServing": PLANNED_SERVING,
        "command": [spec.command, *spec.args],
        "pythonpath": spec.env.get("PYTHONPATH", ""),
        "sourceRoot": spec.source_root.as_posix(),
    }


def _held_tool_server(
    agent_id: str, workspace: Path, held: Mapping[str, object] | None, requested: ToolServerSpec
) -> dict[str, object]:
    """The tool server of a seat the host already held, as the seat's creation recorded it.

    The host keeps the definition it created the seat with and reports none of it, so this
    call's definition is not the seat's. The seat's own provenance names the command it was
    created with: the record the host holds when that one names it, else the record of the
    seat's creation on disk. Without either the plan is unknown, and the requested command
    stands beside it.
    """

    created = _creation_tool_server(held) or _creation_tool_server(
        read_seat_provenance(workspace, agent_id)
    )
    if created is not None:
        command = created["command"]
        plan = planned_serving(command)
        return {
            "name": requested.name,
            "plannedServing": plan,
            **({"plannedServingReason": _NOT_THIS_PRODUCTS_COMMAND} if plan == "unknown" else {}),
            "command": command,
            **{key: created[key] for key in ("pythonpath", "sourceRoot") if key in created},
        }
    return {
        "name": requested.name,
        "plannedServing": "unknown",
        "plannedServingReason": _NO_CREATION_RECORD,
        "requestedCommand": [requested.command, *requested.args],
    }


def explainer_seat_supply(config: McpRuntimeConfig) -> ExplainerSeatSupply:
    """What this build supplies to the agent host's explainer seats for one configuration."""

    return ExplainerSeatSupply(
        selection=lambda repository_id: _selection(config, repository_id),
        launch=lambda request: _tool_server(config, request),
        publish=publish_seat_provenance,
        refusal=ExplainerRefused,
        created_tool_server=_created_tool_server,
        held_tool_server=_held_tool_server,
    )
