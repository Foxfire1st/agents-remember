"""The explainer's seat on the Paseo host: made without a turn, messaged, archived, read.

MIK-R186 rule 5 asks for a seat created with the capsule as its instructions and no first prompt, as
a held role seat is (:mod:`agents_remember.cli.paseo_launch`). The host's ``agent-create`` carries
the tool server (:mod:`agents_remember.canvas.explainer_server`), whose environment names the
workspace with ``AR_EXPLAINER_WORKSPACE`` so Retire can end what the seat started, Chromium included
(rules 3 and 8).

This module is the ``cli`` half: it may call the bridge, and the seat service in ``canvas`` never
does. The service hands in an agent id it derived from the workspace and the generation, and this
module derives the host's ``idempotencyKey`` from the create request's own contents: a create that
is repeated after a lost reply reconciles the same host session, while a create whose request has
changed is a new one instead of the host's ``agent_request_key_conflict``.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard, cast

from agents_remember.application.agent_binding import TOOL_SERVER_NAME
from agents_remember.application.master_architect_record import (
    ExplainerControlHostPorts,
    bind_explainer_control_host,
)
from agents_remember.canvas.explainer_binding import (
    EXPLAINER_BINDING_ENV,
    EXPLAINER_CAPABILITY,
    EXPLAINER_SURFACE,
    validate_explainer_binding,
)
from agents_remember.canvas.explainer_browser import PLAYWRIGHT_ENV
from agents_remember.canvas.explainer_browser import module_file as browser_dependency
from agents_remember.canvas.explainer_paths import INSTRUCTIONS_DIRECTORY, guard_explainer_path
from agents_remember.canvas.explainer_state import AGENT_MARKER, ExplainerRefused
from agents_remember.canvas.paths import PathRefused
from agents_remember.cli.paseo_bridge import (
    PaseoBridgeFailure,
    bridge_call,
)
from agents_remember.cli.paseo_catalog import LaunchSelectionRefused
from agents_remember.cli.paseo_catalog import settings_role_launch as qualified_launch
from agents_remember.cli.paseo_launch import (
    PLANNED_SERVING,
    launching_source_root,
    planned_serving,
    tool_server_definition,
)
from agents_remember.cli.paseo_seat_policy import preapproval_policy
from agents_remember.kernel.atomic_write import atomic_write_text
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig

__all__ = ["SERVER_NAME", "PaseoExplainerHost"]

#: The tool server's name on this seat: the normal AR task server of this build (MIK-R186 @ v2 rule 3).
SERVER_NAME = TOOL_SERVER_NAME
#: The label a seat carries so the host, a curator or a cleanup pass can tell it from any other agent.
CAPABILITY_LABEL = "review-explainer"
#: The one environment name that marks every process of a seat, its children included.
WORKSPACE_MARKER = "AR_EXPLAINER_WORKSPACE"
#: The browser module the seat's publish step loads the page in (a file URL's target, or a module path).
#: The name is the browser owner's own: one spelling, whether the host hands it on or the load reads it.
SEAT_LIVE = "live"
SEAT_CLOSED = "closed"
#: A resume loads the stored session; it is not bounded by an ordinary bridge call's budget.
RESUME_BUDGET_SECONDS = 240.0
SEAT_ARCHIVED = "archived"
SEAT_MISSING = "missing"
PROVENANCE_FILE = "seat-provenance.json"
PROVENANCE_SCHEMA = "ar-explainer-seat-provenance/v1"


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


def _ran_a_turn(view: dict[str, Any]) -> bool:
    """Whether the host's agent view shows that this seat ever ran a turn (MIK-R105 v2 rule 9)."""

    if view.get("lastUserMessageAt"):
        return True
    last = view.get("lastTurn")
    ended = last.get("state") if isinstance(last, dict) else None
    if ended in {"replied", "unreplied"}:
        return True
    if str(view.get("lastStatus") or "") in {"running", "idle"}:
        return True
    return str(view.get("attentionReason") or "") in {"finished", "failed", "cancelled"}


def _launch_env(
    *,
    agent_id: str,
    workspace: Path,
    binding: Mapping[str, Any],
    coordination_root: Path | None = None,
    config: McpRuntimeConfig | None = None,
) -> dict[str, str]:
    """The one launch environment this capability produces: both launch words, always."""

    env = {
        AGENT_MARKER: agent_id,
        WORKSPACE_MARKER: str(workspace),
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
        validate_explainer_binding(binding, coordination_root=coordination_root, config=config)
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


def _verify_features(wanted_features: Mapping[str, Any], stated: Mapping[str, Any]) -> None:
    got_features = stated.get("featureValues")
    if not isinstance(got_features, Mapping):
        raise ExplainerRefused(
            "explainer-seat-config-unapplied",
            f"the host did not report featureValues (expected {dict(wanted_features)!r})",
        )
    for feat_key, feat_val in wanted_features.items():
        if feat_key not in got_features or got_features.get(feat_key) != feat_val:
            raise ExplainerRefused(
                "explainer-seat-config-unapplied",
                f"the host launched the seat with featureValues[{feat_key!r}]="
                f"{got_features.get(feat_key)!r}, not {feat_val!r}",
            )


def _stated_agent_fields(agent: Mapping[str, Any]) -> dict[str, Any]:
    raw_info = agent.get("runtimeInfo")
    runtime_info: Mapping[str, Any] = raw_info if isinstance(raw_info, Mapping) else {}
    raw_features = (
        agent.get("featureValues")
        if isinstance(agent.get("featureValues"), Mapping)
        else runtime_info.get("featureValues")
    )
    return {
        "provider": agent.get("provider") or runtime_info.get("provider"),
        "model": agent.get("model") or runtime_info.get("model"),
        "thinkingOptionId": agent.get("thinkingOptionId")
        or agent.get("effectiveThinkingOptionId")
        or runtime_info.get("thinkingOptionId"),
        "modeId": agent.get("lastModeId")
        or agent.get("modeId")
        or agent.get("currentModeId")
        or runtime_info.get("modeId"),
        "featureValues": dict(raw_features) if isinstance(raw_features, Mapping) else None,
    }


#: The host's words when a create names a seat or a request key it already holds: the request is not
#: wrong, it is a retry, and a retry adopts or replaces what is there instead of failing. The bridge
#: reports most host failures under one code with the host's own word in the message, so the word is
#: what is matched.
_CREATE_CONFLICT_WORDS = ("agent_id_conflict", "agent_request_key_conflict")


def _names_create_conflict(refused: ExplainerRefused) -> bool:
    """Whether this refusal is the host saying a create names something it already holds."""

    said = f"{refused.reason} {refused.detail}"
    return any(word in said for word in _CREATE_CONFLICT_WORDS)


def _request_fingerprint(payload: Mapping[str, Any]) -> str:
    """One digest of a create request's own contents, keyed canonically so a repeat is a repeat.

    Two creates that differ only in field order fingerprint the same; any changed value (provider,
    model, workspace id, capsule, tool server) fingerprints differently, which is what makes the
    host's per-key receipt adopt an identical retry and admit a changed one.
    """

    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def _require_applied(reply: dict[str, Any], create: dict[str, Any]) -> dict[str, Any]:
    """Refuse a seat the host launched on values other than the ones the settings chose.

    The permission mode is not checked: a start either names one the host applies or leaves
    the choice to the host, and the host's own answer, recorded with the launch, says which
    mode the seat runs. Refusing on it would claim a rule the product does not own.
    """

    requested_keys = [
        key for key in ("model", "thinkingOptionId", "featureValues") if create.get(key)
    ]
    agent = reply.get("agent") if isinstance(reply, dict) else None
    if not isinstance(agent, dict):
        if requested_keys:
            raise ExplainerRefused(
                "explainer-seat-config-unapplied",
                f"the host returned no agent record to verify {', '.join(requested_keys)}",
            )
        return {}
    stated = _stated_agent_fields(agent)
    if (
        create.get("provider")
        and stated.get("provider")
        and str(create["provider"]) != str(stated["provider"])
    ):
        raise ExplainerRefused(
            "explainer-seat-config-unapplied",
            f"the host launched the seat with provider {stated['provider']!r}, "
            f"not {create['provider']!r}",
        )
    for key in ("model", "thinkingOptionId"):
        wanted = create.get(key)
        got = stated.get(key)
        if not wanted:
            continue
        if not got:
            raise ExplainerRefused(
                "explainer-seat-config-unapplied",
                f"the host did not report {key} for the launched seat (expected {wanted!r})",
            )
        if str(wanted) != str(got):
            raise ExplainerRefused(
                "explainer-seat-config-unapplied",
                f"the host launched the seat with {key} {got!r}, not the {wanted!r} the settings chose",
            )
    wanted_features = create.get("featureValues")
    if isinstance(wanted_features, Mapping) and wanted_features:
        _verify_features(wanted_features, stated)
    return stated


def _write_provenance(workspace: Path, provenance: Mapping[str, Any]) -> None:
    if not workspace.is_dir() or workspace.is_symlink():
        return
    with suppress(PathRefused, OSError):
        folder = workspace / INSTRUCTIONS_DIRECTORY
        guard_explainer_path(folder, root=workspace.parent, label="explainer instructions")
        folder.mkdir(exist_ok=True)
        target = folder / PROVENANCE_FILE
        guard_explainer_path(target, root=workspace.parent, label="explainer seat provenance")
        atomic_write_text(target, json.dumps(dict(provenance), indent=2, sort_keys=True) + "\n")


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


def _creation_tool_server(record: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """The tool server a seat's record names with the command it was created with, if it does.

    A record this host holds in memory can be a cancel's or a resume's state of a seat it did not
    create (the seat's id and a flag), with no tool server in it: that record names no command.
    """

    created = (record or {}).get("toolServer")
    if isinstance(created, Mapping) and _is_command(created.get("command")):
        return created
    return None


def _created_tool_server(server: Mapping[str, Any]) -> dict[str, Any]:
    """The tool server of a seat this call created: the definition it was created with."""

    return {
        "name": SERVER_NAME,
        "plannedServing": PLANNED_SERVING,
        "command": [server["command"], *server["args"]],
        "pythonpath": server["env"].get("PYTHONPATH", ""),
        "sourceRoot": launching_source_root().as_posix(),
    }


def _read_provenance(workspace: Path, agent_id: str) -> Mapping[str, Any] | None:
    """The provenance a seat's creation wrote in its workspace, when it names this seat."""

    target = workspace / INSTRUCTIONS_DIRECTORY / PROVENANCE_FILE
    try:
        guard_explainer_path(target, root=workspace.parent, label="explainer seat provenance")
        recorded = json.loads(target.read_text(encoding="utf-8"))
    except (PathRefused, OSError, ValueError):
        return None
    if not isinstance(recorded, dict) or recorded.get("agentId") != agent_id:
        return None
    return recorded


def _resume_payload(config: McpRuntimeConfig, agent_id: str, repository_id: str) -> dict[str, Any]:
    """The resume call's payload: the seat's id, plus the settings role's model/effort/mode."""

    payload: dict[str, Any] = {"agentId": agent_id}
    if not repository_id:
        return payload
    try:
        _provider, options = qualified_launch(config, repository_id)
    except LaunchSelectionRefused as refused:
        raise ExplainerRefused("explainer-seat-config", str(refused)) from refused
    for option, native in (
        ("model", "model"),
        ("effort", "thinkingOptionId"),
        ("mode", "modeId"),
    ):
        if options.get(option):
            payload[native] = options[option]
    return payload


def _resume_answer(reply: dict[str, Any]) -> dict[str, Any]:
    """The resume reply's own part, or an empty record for a reply that has none."""

    answer = reply.get("resume")
    return answer if isinstance(answer, dict) else {}


def _merge_stated_launch(agent_view: Mapping[str, Any], stored: dict[str, Any]) -> None:
    """Merge the host's own statement of a resumed seat under the provenance's names."""

    stated = _stated_agent_fields(agent_view)
    for key, value in (
        ("provider", stated.get("provider")),
        ("model", stated.get("model")),
        ("effort", stated.get("thinkingOptionId")),
        ("mode", stated.get("modeId")),
        ("featureValues", stated.get("featureValues")),
    ):
        if value:
            stored.setdefault(key, value)


class PaseoExplainerHost:
    """What the seat service asks of the host, answered through the one bridge."""

    def __init__(self, config: McpRuntimeConfig, *, clock: Any = None) -> None:
        self._config = config
        self._clock = clock
        self._provenance: dict[str, dict[str, Any]] = {}
        self._unknown_sends: set[tuple[str, str]] = set()

    def _call(self, command: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return bridge_call(self._config, command, payload)
        except PaseoBridgeFailure as error:
            raise ExplainerRefused(f"host-{error.code}", str(error)) from error

    def create_seat(
        self,
        *,
        agent_id: str,
        workspace: Path,
        title: str,
        capsule: str,
        labels: Any = None,
    ) -> dict[str, Any]:
        """Create the seat with the capsule as its instructions and no first prompt."""

        named = dict(labels or {})
        repository_id = str(named.get("ar.repository") or "")
        if not repository_id:
            raise ExplainerRefused(
                "explainer-repository-unknown",
                "a seat names the repository whose capsule it is started with",
            )
        if named.get("ar.capability") != CAPABILITY_LABEL:
            raise ExplainerRefused(
                "explainer-seat-label-refused",
                f"an explainer seat carries ar.capability={CAPABILITY_LABEL!r}, not "
                f"{named.get('ar.capability')!r}",
            )
        try:
            provider, options = qualified_launch(self._config, repository_id)
        except LaunchSelectionRefused as refused:
            # A role setting the runtime cannot honour is the page's answer to name, not a traceback:
            # every explainer route hands the page a refusal and never an internal error.
            raise ExplainerRefused("explainer-seat-config", str(refused)) from refused
        opened = self._call("workspace-open", {"cwd": str(workspace)})
        workspace_id = str((opened.get("workspace") or {}).get("id") or "")
        binding = {
            "capability": EXPLAINER_CAPABILITY,
            "agent": agent_id,
            "request": str(named.get("ar.request") or f"create:{agent_id}"),
            "repository": repository_id,
            "task": str(named.get("ar.task") or ""),
            "leaf": workspace.name,
            "workspace": str(workspace),
            "generation": int(str(named.get("ar.explainer-generation") or 1)),
            "seat": agent_id,
        }
        launch_env = _launch_env(
            agent_id=agent_id,
            workspace=workspace,
            binding=binding,
            coordination_root=self._config.coordination_root,
        )
        server = tool_server_definition(
            self._config.config_path, cast("Any", _ExplainerServerBinding(agent_id, launch_env))
        )
        create: dict[str, Any] = {
            "agentId": agent_id,
            "workspaceId": workspace_id,
            "provider": provider,
            "title": title,
            "labels": named,
            "mcpServers": {SERVER_NAME: server},
            "systemPrompt": capsule,
        }
        # Add the explainer's own tools to the task-seat grant so a render or grade can run
        # without waiting for a prompt. The shared policy supplies the provider's grant.
        policy = preapproval_policy(provider, SERVER_NAME, EXPLAINER_SURFACE)
        if policy is not None:
            create["toolPolicy"] = policy
        for option, native in (
            ("model", "model"),
            ("effort", "thinkingOptionId"),
            ("mode", "modeId"),
            ("featureValues", "featureValues"),
        ):
            if options.get(option):
                create[native] = options[option]
        # The host keeps one receipt per request key and refuses the same key with a different
        # payload (`agent_request_key_conflict`). One key per agent id therefore broke every retry
        # whose request had changed -- a provider switch, or a workspace whose host id moved. The
        # key now names the request itself: an identical retry adopts the earlier receipt and a
        # changed one is a new create instead of a collision (MIK-R211 v2 rule 6).
        create["idempotencyKey"] = f"explainer:{agent_id}:{_request_fingerprint(create)}"
        stated, adopted = self._create_or_adopt(create, agent_id=agent_id, provider=provider)
        return self._record_seat(
            agent_id=agent_id,
            workspace=workspace,
            workspace_id=workspace_id,
            repository_id=repository_id,
            provider=provider,
            options=options,
            stated=stated,
            server=server,
            adopted=adopted,
        )

    def _create_or_adopt(
        self, create: dict[str, Any], *, agent_id: str, provider: str
    ) -> tuple[Mapping[str, Any], bool]:
        """Create the seat, or adopt the one the host already holds for this id.

        Retrying after a failure is the developer's normal move, and by then the host may already
        hold this seat from the attempt that failed -- under this id (`agent_id_conflict`) or under
        this request key with an older payload (`agent_request_key_conflict`). Adopting it makes the
        retry land on that same seat, which is the only seat the id can name (MIK-R211 v2 rule 6).

        Nothing is archived here. A seat the developer may still be reading is not this build's to
        retire, and the host keeps an archived seat's id, so an archive would turn one retry into
        two failures. A seat whose provider is not the one this request asked for is adopted and the
        difference is recorded, so the page shows what actually runs.
        """

        conflict: ExplainerRefused | None = None
        try:
            return _require_applied(self._call("agent-create", create), create), False
        except ExplainerRefused as refused:
            if not _names_create_conflict(refused):
                raise
            conflict = refused
        view = self._call("agent-state", {"agentId": agent_id}).get("agent")
        if isinstance(view, dict) and not view.get("archivedAt"):
            stated = dict(_stated_agent_fields(view))
            settled = stated.get("provider")
            if settled and provider and str(settled) != str(provider):
                stated["requestedProvider"] = provider
            return stated, True
        raise ExplainerRefused(
            "explainer-seat-held",
            f"the host already holds the seat {agent_id} for this generation and it is archived; "
            f"press Retire to clear it, then Send again ({conflict.detail if conflict else ''})",
        ) from conflict

    def _record_seat(  # noqa: PLR0913 - one seat, one record: every field here is part of it
        self,
        *,
        agent_id: str,
        workspace: Path,
        workspace_id: str,
        repository_id: str,
        provider: str,
        options: Mapping[str, Any],
        stated: Mapping[str, Any],
        server: Mapping[str, Any],
        adopted: bool,
    ) -> dict[str, Any]:
        """Write and return the seat's provenance, whether it was created or adopted."""

        provenance: dict[str, Any] = {
            "schema": PROVENANCE_SCHEMA,
            "agentId": agent_id,
            "workspaceId": workspace_id,
            "repository": repository_id,
            "provider": provider,
            "adopted": adopted,
            **(
                {"adoptedProvider": stated.get("provider")}
                if adopted and stated.get("provider") and stated.get("provider") != provider
                else {}
            ),
            "model": stated.get("model") or options.get("model"),
            "effort": stated.get("thinkingOptionId") or options.get("effort"),
            # The mode is the host's report alone: a host that names none leaves this absent
            # while choices.mode keeps what the settings asked for and where it came from.
            "mode": stated.get("modeId"),
            "featureValues": dict(
                stated.get("featureValues") or options.get("featureValues") or {}
            ),
            "choices": dict(options.get("choices") or {}),
            # The host's own observation, kept apart from the requested choices above: a host
            # that reports a different mode, or none, is recorded as it answered.
            "observedChoices": {
                "mode": {"value": stated.get("modeId"), "source": "host report"},
            },
            "extraArgs": dict(options.get("extraArgs") or {}),
            "toolServer": (
                self._held_tool_server(agent_id, workspace, server)
                if adopted
                else _created_tool_server(server)
            ),
        }
        self._provenance[agent_id] = provenance
        _write_provenance(workspace, provenance)
        return provenance

    def _held_tool_server(
        self, agent_id: str, workspace: Path, requested: Mapping[str, Any]
    ) -> dict[str, Any]:
        """The tool server of a seat the host already held, as the seat's creation recorded it.

        The host keeps the definition it created the seat with and reports none of it, so this
        call's definition is not the seat's. The seat's own provenance names the command it was
        created with: the record this host holds when that one names it, else the record of the
        seat's creation on disk. Without either the plan is unknown, and the requested command
        stands beside it.
        """

        created = _creation_tool_server(self._provenance.get(agent_id)) or _creation_tool_server(
            _read_provenance(workspace, agent_id)
        )
        if created is not None:
            command = created["command"]
            plan = planned_serving(command)
            return {
                "name": SERVER_NAME,
                "plannedServing": plan,
                **(
                    {"plannedServingReason": _NOT_THIS_PRODUCTS_COMMAND}
                    if plan == "unknown"
                    else {}
                ),
                "command": command,
                **{key: created[key] for key in ("pythonpath", "sourceRoot") if key in created},
            }
        return {
            "name": SERVER_NAME,
            "plannedServing": "unknown",
            "plannedServingReason": _NO_CREATION_RECORD,
            "requestedCommand": [requested["command"], *requested["args"]],
        }

    def send(self, agent_id: str, text: str, *, message_id: str | None = None) -> dict[str, Any]:
        resolved_id = message_id or str(uuid.uuid4())
        if (agent_id, resolved_id) in self._unknown_sends:
            with suppress(ExplainerRefused):
                present = self._call(
                    "agent-has-message", {"agentId": agent_id, "messageId": resolved_id}
                )
                if present.get("present") is True:
                    self._unknown_sends.discard((agent_id, resolved_id))
                    return {
                        "status": "delivered",
                        "messageId": resolved_id,
                        "reconciled": True,
                    }
        try:
            reply = self._call(
                "agent-send",
                {
                    "agentId": agent_id,
                    "text": f"[developer] {text}",
                    "messageId": resolved_id,
                },
            )
        except ExplainerRefused as error:
            if "send_outcome_unknown" in error.reason or "timeout" in error.reason:
                self._unknown_sends.add((agent_id, resolved_id))
            raise
        self._unknown_sends.discard((agent_id, resolved_id))
        delivery = reply.get("delivery") or {}
        if not delivery.get("delivered"):
            if delivery.get("held") or delivery.get("refused") == "held":
                return {"status": "held", "messageId": resolved_id}
            if delivery.get("permissionPending") is True or delivery.get("refused") in {
                "busy",
                "permission-pending",
            }:
                # MIK-R105 rule 8: the host asks permission. The prompt is preserved for the
                # developer and reported truthfully; the message is held, never answered by a
                # delivery that denies it.
                return {
                    "status": "held",
                    "messageId": resolved_id,
                    "permissionPending": True,
                }
            raise ExplainerRefused(
                "explainer-message-refused",
                str(delivery.get("detail") or "the host did not take the message"),
            )
        return {
            "status": "delivered",
            "messageId": resolved_id,
            "turnId": delivery.get("turnId"),
        }

    def resume(self, agent_id: str) -> dict[str, Any]:
        """Open a closed seat again, without a turn, at the settings role's model and effort.

        The reopen sends the same field names a start sends, and the host resumes the saved
        timeline: the call's mode is a statement of intent, the seat keeps the mode it already
        runs, and the record keeps the mode the host reports rather than one this call restates.

        Rule 5: a host restart leaves the same seat. The settings role's choices are sent at
        resume as at create (MIK-R105 v3), so the host call carries them under the same names and
        the host's own statement of the resumed seat is checked; a seat the host reports pending a
        permission decision answers that truthfully instead of claiming a resume that did not
        happen.
        """

        stored: dict[str, Any] = dict(self._provenance.get(agent_id) or {"agentId": agent_id})
        payload = _resume_payload(self._config, agent_id, str(stored.get("repository") or ""))
        try:
            reply = bridge_call(
                self._config,
                "agent-resume",
                payload,
                timeout_seconds=RESUME_BUDGET_SECONDS,
            )
        except PaseoBridgeFailure as error:
            if self.seat_state(agent_id) != SEAT_LIVE:
                raise ExplainerRefused(f"host-{error.code}", str(error)) from error
            return {**stored, "resumed": True}
        resume_answer = _resume_answer(reply)
        agent_view = reply.get("agent") if isinstance(reply, dict) else None
        if isinstance(agent_view, dict):
            _require_applied({"agent": agent_view}, payload)
            _merge_stated_launch(agent_view, stored)
        if resume_answer.get("permissionPending") is True or (
            resume_answer.get("refusal") == "permission-pending"
        ):
            stored["resumed"] = False
            stored["permissionPending"] = True
            self._provenance[agent_id] = stored
            return stored
        if not resume_answer.get("resumed") and self.seat_state(agent_id) != SEAT_LIVE:
            detail = str(resume_answer.get("refusal") or "the host did not resume it")
            raise ExplainerRefused("explainer-seat-refused", detail)
        stored["resumed"] = True
        self._provenance[agent_id] = stored
        return stored

    def archive(self, agent_id: str) -> None:
        reply = self._call("agent-archive", {"agentId": agent_id})
        if not isinstance(reply, dict):
            raise ExplainerRefused(
                "explainer-archive-failed", f"the host returned no archive reply for {agent_id}"
            )
        if reply.get("found") is False or reply.get("archived") is True:
            return
        if "found" not in reply and "archived" not in reply and not reply.get("reason"):
            return
        raise ExplainerRefused(
            "explainer-archive-failed",
            f"the host did not archive agent {agent_id}: {reply.get('reason') or reply}",
        )

    def seat_state(self, agent_id: str) -> str:
        """Live, closed, archived or missing, from the host's own agent view (rule 5)."""

        view = self._call("agent-state", {"agentId": agent_id}).get("agent")
        if view is None or not isinstance(view, dict):
            return SEAT_MISSING
        if view.get("archivedAt"):
            return SEAT_ARCHIVED
        status = str(view.get("status") or "")
        if status in {"running", "idle", "initializing"} or view.get("turnActive") is True:
            return SEAT_LIVE
        if status == "closed" and _ran_a_turn(view):
            return SEAT_CLOSED
        return SEAT_MISSING

    def in_turn(self, agent_id: str) -> bool:
        """Whether the seat is in a turn now; fails closed when turn facts are absent (rule 6)."""

        reply = self._call("agent-state", {"agentId": agent_id})
        view = reply.get("agent") if isinstance(reply, dict) else None
        if not isinstance(view, dict):
            return True
        if view.get("archivedAt"):
            return False
        turn_active = view.get("turnActive")
        status = str(view.get("status") or "")
        if turn_active is True or status in {"running", "initializing"}:
            return True
        if status == "closed":
            # A closed agent is not in a turn, whatever the turn field says. The host names a seat
            # `closed` after its turn ends and does not restate `turnActive`; reading that as "facts
            # absent" made every closed seat refuse an Update as `explainer-in-turn` for ever.
            return False
        if "turnActive" not in view or turn_active is not False:
            return True
        return status not in {"idle", "closed"}

    def cancel(self, agent_id: str, *, request_id: str) -> dict[str, Any]:
        """Cancel this exact seat's pending turn at the exact request (MIK-R105 v1 rule 9).

        Cancellation is the daemon's named cancel for this one agent: it never archives or
        replaces the seat, and it changes no launch choice. The answer is the host's own
        after-state with the request identity: whether a turn was running and stopped, whether a
        permission decision was open and is now closed, and whether the host names no such seat
        (the request's outcome then stays uncertain).
        """

        stored: dict[str, Any] = dict(self._provenance.get(agent_id) or {"agentId": agent_id})
        reply = self._call("agent-cancel", {"agentId": agent_id, "requestId": request_id})
        view = reply.get("agent") if isinstance(reply, dict) else None
        if not isinstance(view, dict):
            return {
                "status": "cancelled",
                "agentId": agent_id,
                "requestId": request_id,
                "turnStopped": False,
                "requestUncertain": True,
            }
        in_turn_after = view.get("turnActive") is True or str(view.get("status") or "") in {
            "running",
            "initializing",
        }
        pending_after = list(view.get("pendingPermissions") or [])
        # The decision the prompt asked for is closed: nothing stays pending in the host's own
        # record of this seat.
        stored["permissionPending"] = False
        self._provenance[agent_id] = stored
        return {
            "status": "cancelled",
            "agentId": agent_id,
            "requestId": request_id,
            "turnStopped": not in_turn_after,
            "permissionClosed": not pending_after,
            "requestUncertain": False,
            "agent": view,
        }


bind_explainer_control_host(
    ExplainerControlHostPorts(host_factory=PaseoExplainerHost, bridge_send=bridge_call)
)
