"""The explainer's seat on the Paseo host: made without a turn, messaged, archived, read.

MIK-R186 rule 5 asks for a seat created with the capsule as its instructions and no first prompt, as
a held role seat is (:mod:`agents_remember.cli.paseo_launch`). The host's ``agent-create`` carries
the tool server (:mod:`agents_remember.canvas.explainer_server`), whose environment names the
workspace with ``AR_EXPLAINER_WORKSPACE`` so Retire can end what the seat started, Chromium included
(rules 3 and 8).

This module is the ``cli`` half: it may call the bridge, and the seat service in ``canvas`` never
does. What AR owns of the seat -- the settings role's choices, the bound task server with its
launch words, the provenance record and the explainer's named refusal -- arrives through the
:class:`~agents_remember.models.host.port.ExplainerSeatSupply` the composition hands in. The
service hands in an agent id it derived from the workspace and the generation, and this module
derives the host's ``idempotencyKey`` from the create request's own contents: a create that
is repeated after a lost reply reconciles the same host session, while a create whose request has
changed is a new one instead of the host's ``agent_request_key_conflict``.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from agents_remember.cli.paseo_bridge import (
    PaseoBridgeFailure,
    bridge_call,
)
from agents_remember.cli.paseo_seat_policy import preapproval_policy
from agents_remember.errors import SeatRefusal
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import (
    ExplainerLaunchRequest,
    ExplainerSeatSupply,
    LaunchSelection,
    ToolServerSpec,
)

__all__ = ["AGENT_MARKER", "PaseoExplainerHost"]

#: The label a seat carries so the host, a curator or a cleanup pass can tell it from any other agent.
CAPABILITY_LABEL = "review-explainer"
#: The host's environment entry that carries the seat id into every process the seat starts; the
#: explainer's retirement scans processes by the same spelling.
AGENT_MARKER = "PASEO_AGENT_ID"
SEAT_LIVE = "live"
SEAT_CLOSED = "closed"
#: A resume loads the stored session; it is not bounded by an ordinary bridge call's budget.
RESUME_BUDGET_SECONDS = 240.0
SEAT_ARCHIVED = "archived"
SEAT_MISSING = "missing"
PROVENANCE_SCHEMA = "ar-explainer-seat-provenance/v1"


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


def _verify_features(
    wanted_features: Mapping[str, Any], stated: Mapping[str, Any], refusal: type[SeatRefusal]
) -> None:
    got_features = stated.get("featureValues")
    if not isinstance(got_features, Mapping):
        raise refusal(
            "explainer-seat-config-unapplied",
            f"the host did not report featureValues (expected {dict(wanted_features)!r})",
        )
    for feat_key, feat_val in wanted_features.items():
        if feat_key not in got_features or got_features.get(feat_key) != feat_val:
            raise refusal(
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


def _names_create_conflict(refused: SeatRefusal) -> bool:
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


def _require_applied(
    reply: dict[str, Any], create: dict[str, Any], refusal: type[SeatRefusal]
) -> dict[str, Any]:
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
            raise refusal(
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
        raise refusal(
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
            raise refusal(
                "explainer-seat-config-unapplied",
                f"the host did not report {key} for the launched seat (expected {wanted!r})",
            )
        if str(wanted) != str(got):
            raise refusal(
                "explainer-seat-config-unapplied",
                f"the host launched the seat with {key} {got!r}, not the {wanted!r} the settings chose",
            )
    wanted_features = create.get("featureValues")
    if isinstance(wanted_features, Mapping) and wanted_features:
        _verify_features(wanted_features, stated, refusal)
    return stated


def _resume_payload(selection: LaunchSelection | None, agent_id: str) -> dict[str, Any]:
    """The resume call's payload: the seat's id, plus the settings role's model/effort/mode."""

    payload: dict[str, Any] = {"agentId": agent_id}
    if selection is None:
        return payload
    for value, native in (
        (selection.model, "model"),
        (selection.effort, "thinkingOptionId"),
        (selection.mode, "modeId"),
    ):
        if value:
            payload[native] = value
    return payload


def _create_request(  # noqa: PLR0913 - one create: each field is part of the host request
    *,
    agent_id: str,
    workspace_id: str,
    title: str,
    labels: Mapping[str, str],
    capsule: str,
    selection: LaunchSelection,
    spec: ToolServerSpec,
) -> dict[str, Any]:
    """The host's create request for one explainer seat, without its idempotency key.

    The task server is encoded as the host's stdio entry, field for field what the launch builder
    states, so the request fingerprints the same as before the builder's facts were handed in.
    """

    server = {
        "type": "stdio",
        "command": spec.command,
        "args": list(spec.args),
        "env": dict(spec.env),
    }
    create: dict[str, Any] = {
        "agentId": agent_id,
        "workspaceId": workspace_id,
        "provider": selection.provider,
        "title": title,
        "labels": labels,
        "mcpServers": {spec.name: server},
        "systemPrompt": capsule,
    }
    # Add the explainer's own tools to the task-seat grant so a render or grade can run
    # without waiting for a prompt. The shared policy supplies the provider's grant.
    policy = preapproval_policy(selection.provider, spec.name, spec.preapproved_tools)
    if policy is not None:
        create["toolPolicy"] = policy
    for value, native in (
        (selection.model, "model"),
        (selection.effort, "thinkingOptionId"),
        (selection.mode, "modeId"),
        (dict(selection.feature_values), "featureValues"),
    ):
        if value:
            create[native] = value
    return create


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

    def __init__(
        self, config: McpRuntimeConfig, supply: ExplainerSeatSupply, *, clock: Any = None
    ) -> None:
        self._config = config
        self._supply = supply
        self._clock = clock
        self._provenance: dict[str, dict[str, Any]] = {}
        self._unknown_sends: set[tuple[str, str]] = set()

    def _call(self, command: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return bridge_call(self._config, command, payload)
        except PaseoBridgeFailure as error:
            raise self._supply.refusal(f"host-{error.code}", str(error)) from error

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
            raise self._supply.refusal(
                "explainer-repository-unknown",
                "a seat names the repository whose capsule it is started with",
            )
        if named.get("ar.capability") != CAPABILITY_LABEL:
            raise self._supply.refusal(
                "explainer-seat-label-refused",
                f"an explainer seat carries ar.capability={CAPABILITY_LABEL!r}, not "
                f"{named.get('ar.capability')!r}",
            )
        selection = self._supply.selection(repository_id)
        opened = self._call("workspace-open", {"cwd": str(workspace)})
        workspace_id = str((opened.get("workspace") or {}).get("id") or "")
        spec = self._supply.launch(
            ExplainerLaunchRequest(
                agent_id=agent_id, workspace=workspace, labels=named, seat_marker=AGENT_MARKER
            )
        )
        create = _create_request(
            agent_id=agent_id,
            workspace_id=workspace_id,
            title=title,
            labels=named,
            capsule=capsule,
            selection=selection,
            spec=spec,
        )
        # The host keeps one receipt per request key and refuses the same key with a different
        # payload (`agent_request_key_conflict`). One key per agent id therefore broke every retry
        # whose request had changed -- a provider switch, or a workspace whose host id moved. The
        # key now names the request itself: an identical retry adopts the earlier receipt and a
        # changed one is a new create instead of a collision (MIK-R211 v2 rule 6).
        create["idempotencyKey"] = f"explainer:{agent_id}:{_request_fingerprint(create)}"
        stated, adopted = self._create_or_adopt(
            create, agent_id=agent_id, provider=selection.provider
        )
        return self._record_seat(
            agent_id=agent_id,
            workspace=workspace,
            workspace_id=workspace_id,
            repository_id=repository_id,
            selection=selection,
            stated=stated,
            spec=spec,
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

        conflict: SeatRefusal | None = None
        try:
            return (
                _require_applied(self._call("agent-create", create), create, self._supply.refusal),
                False,
            )
        except SeatRefusal as refused:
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
        raise self._supply.refusal(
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
        selection: LaunchSelection,
        stated: Mapping[str, Any],
        spec: ToolServerSpec,
        adopted: bool,
    ) -> dict[str, Any]:
        """Publish and return the seat's provenance, whether it was created or adopted."""

        provider = selection.provider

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
            "model": stated.get("model") or selection.model,
            "effort": stated.get("thinkingOptionId") or selection.effort,
            # The mode is the host's report alone: a host that names none leaves this absent
            # while choices.mode keeps what the settings asked for and where it came from.
            "mode": stated.get("modeId"),
            "featureValues": dict(stated.get("featureValues") or selection.feature_values or {}),
            "choices": dict(selection.choices or {}),
            # The host's own observation, kept apart from the requested choices above: a host
            # that reports a different mode, or none, is recorded as it answered.
            "observedChoices": {
                "mode": {"value": stated.get("modeId"), "source": "host report"},
            },
            "extraArgs": dict(selection.extra_args or {}),
            "toolServer": (
                self._supply.held_tool_server(
                    agent_id, workspace, self._provenance.get(agent_id), spec
                )
                if adopted
                else self._supply.created_tool_server(spec)
            ),
        }
        self._provenance[agent_id] = provenance
        self._supply.publish(workspace, provenance)
        return provenance

    def send(self, agent_id: str, text: str, *, message_id: str | None = None) -> dict[str, Any]:
        resolved_id = message_id or str(uuid.uuid4())
        if (agent_id, resolved_id) in self._unknown_sends:
            with suppress(SeatRefusal):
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
        except SeatRefusal as error:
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
            raise self._supply.refusal(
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
        repository_id = str(stored.get("repository") or "")
        selection = self._supply.selection(repository_id) if repository_id else None
        payload = _resume_payload(selection, agent_id)
        try:
            reply = bridge_call(
                self._config,
                "agent-resume",
                payload,
                timeout_seconds=RESUME_BUDGET_SECONDS,
            )
        except PaseoBridgeFailure as error:
            if self.seat_state(agent_id) != SEAT_LIVE:
                raise self._supply.refusal(f"host-{error.code}", str(error)) from error
            return {**stored, "resumed": True}
        resume_answer = _resume_answer(reply)
        agent_view = reply.get("agent") if isinstance(reply, dict) else None
        if isinstance(agent_view, dict):
            _require_applied({"agent": agent_view}, payload, self._supply.refusal)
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
            raise self._supply.refusal("explainer-seat-refused", detail)
        stored["resumed"] = True
        self._provenance[agent_id] = stored
        return stored

    def archive(self, agent_id: str) -> None:
        reply = self._call("agent-archive", {"agentId": agent_id})
        if not isinstance(reply, dict):
            raise self._supply.refusal(
                "explainer-archive-failed", f"the host returned no archive reply for {agent_id}"
            )
        if reply.get("found") is False or reply.get("archived") is True:
            return
        if "found" not in reply and "archived" not in reply and not reply.get("reason"):
            return
        raise self._supply.refusal(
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
