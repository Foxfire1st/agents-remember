"""Resolve role-message addresses against this line's execution receipts and live agents."""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from pydantic import ValidationError

from agents_remember.application.agent_binding import AgentBinding
from agents_remember.application.role_launch_context import (
    resolve_role_launch_context,
    selection_binding,
)
from agents_remember.cli.investigator_receipts import (
    investigator_has_document,
    open_investigator_receipts,
)
from agents_remember.cli.role_held_store import HeldSeatClosed, held_seat_ref
from agents_remember.cli.role_launch_preparation import ROLE_START_TOOL
from agents_remember.cli.role_launch_receipts import (
    _read_receipt,
    _receipt_path,
    _taskless_execution_receipts,
)
from agents_remember.cli.role_message_delivery import (
    _live_agents,
    _Recipient,
    _Refused,
)
from agents_remember.controlplane.held_store_discovery import EXECUTIONS_DIRECTORY
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.role_agents import RoleMessageCall
from agents_remember.models.role_identity import LEAF_ROLES, TASKLESS_ROLES, canonical_role
from agents_remember.models.role_launcher import RoleSelection
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks.document_refs import TaskDocumentRefError

# More candidates are refused as ambiguous rather than selected without a complete read.
_CANDIDATE_LIMIT = 24
_NO_AGENT_STATUSES = frozenset({"stopped", "rejected"})
_UNFINISHED_START_STATUSES = frozenset({"starting", "unknown"})
_REF_SLOTS: tuple[tuple[str, str], ...] = (
    ("sprint_document_ref", "sprintDocumentRef"),
    ("master_document_ref", "masterDocumentRef"),
    ("task_document_ref", "taskDocumentRef"),
)


def _resolve_recipient(
    config: McpRuntimeConfig, call: RoleMessageCall, binding: AgentBinding
) -> _Recipient:
    if call.agent_id is None and call.role is None:
        raise _not_found(
            "Name the recipient with agent_id, with role plus the task references its class "
            "requires (sprint_document_ref, master_document_ref, task_document_ref), or with "
            "agent_id plus matching role and/or document references. Neither agent_id nor role "
            "was supplied; no other argument names a recipient."
        )
    if call.agent_id is not None:
        recipient = _recipient_by_id(config, call)
        _verify_recipient_agreement(recipient, call)
    else:
        recipient = _recipient_by_selection(config, call, binding.agent_id)
    if recipient.agent_id == binding.agent_id:
        raise _not_found("The recipient this resolves to is the calling agent itself.")
    return recipient


def _verify_recipient_agreement(recipient: _Recipient, call: RoleMessageCall) -> None:
    """Refuse fail-closed when role or document refs supplied beside agent_id disagree."""
    supplied_refs: dict[str, TaskDocumentRef] = {}
    for call_field, _selection_key in _REF_SLOTS:
        raw = getattr(call, call_field)
        if raw is not None:
            supplied_refs[call_field] = _parse_doc_ref(
                raw, field_name=call_field, agent_id=recipient.agent_id
            )
    if call.role is None and not supplied_refs:
        return
    recorded_role = _recorded_receipt_role(recipient)
    if call.role is not None:
        _verify_role_agreement(recipient, recorded_role, call.role)
    if supplied_refs:
        _verify_document_refs(recipient, recorded_role, supplied_refs)


def _canonical_nonempty(value: Any) -> str | None:
    return canonical_role(value) if isinstance(value, str) and value else None


def _recorded_receipt_role(recipient: _Recipient) -> str:
    """Canonical role recorded on the resolved receipt (top-level and selection must agree)."""
    receipt = recipient.receipt
    selection = receipt.get("selection")
    canonical_top = _canonical_nonempty(receipt.get("role"))
    canonical_sel = _canonical_nonempty(
        selection.get("role") if isinstance(selection, Mapping) else None
    )
    if canonical_top and canonical_sel and canonical_top != canonical_sel:
        raise _not_found(
            f"Agent {recipient.agent_id} receipt records conflicting roles "
            f"{canonical_top!r} and {canonical_sel!r}; cannot verify address agreement.",
            recipientAgentId=recipient.agent_id,
        )
    resolved = canonical_top or canonical_sel
    if not resolved:
        raise _not_found(
            f"Agent {recipient.agent_id} receipt records no role to verify against.",
            recipientAgentId=recipient.agent_id,
        )
    return resolved


def _verify_role_agreement(recipient: _Recipient, recorded_role: str, requested_role: str) -> None:
    normalized = canonical_role(requested_role)
    if normalized == recorded_role:
        return
    requested_label = (
        f"{requested_role!r} (canonical {normalized!r})"
        if requested_role != normalized
        else repr(requested_role)
    )
    raise _not_found(
        f"Agent {recipient.agent_id} has role {recorded_role!r}, which contradicts requested "
        f"role {requested_label}.",
        recipientAgentId=recipient.agent_id,
    )


def _parse_doc_ref(value: Any, *, field_name: str, agent_id: str) -> TaskDocumentRef:
    if isinstance(value, TaskDocumentRef):
        return value
    try:
        return TaskDocumentRef.model_validate(value)
    except ValidationError as error:
        raise _not_found(
            f"Cannot verify {field_name} for agent {agent_id}: invalid document reference "
            f"({error}).",
            recipientAgentId=agent_id,
        ) from error


def _expected_ref_for_slot(
    recorded_role: str,
    call_field: str,
    recorded: Mapping[str, TaskDocumentRef | None],
) -> TaskDocumentRef | None:
    expected = recorded[call_field]
    # A manager's selection stores its master document in masterDocumentRef with
    # taskDocumentRef unset; accept task_document_ref when it names that same master document.
    if call_field == "task_document_ref" and recorded_role == "manager" and expected is None:
        return recorded["master_document_ref"]
    return expected


def _verify_document_refs(
    recipient: _Recipient,
    recorded_role: str,
    supplied: dict[str, TaskDocumentRef],
) -> None:
    agent_id = recipient.agent_id
    selection = recipient.receipt.get("selection")
    if not isinstance(selection, Mapping):
        raise _not_found(
            f"Agent {agent_id} receipt has no recorded selection to verify supplied document "
            "references against.",
            recipientAgentId=agent_id,
        )
    recorded = {
        call_field: (
            _parse_doc_ref(raw, field_name=selection_key, agent_id=agent_id)
            if (raw := selection.get(selection_key)) is not None
            else None
        )
        for call_field, selection_key in _REF_SLOTS
    }
    for call_field, supplied_ref in supplied.items():
        expected_ref = _expected_ref_for_slot(recorded_role, call_field, recorded)
        if expected_ref is None:
            raise _not_found(
                f"Agent {agent_id} ({recorded_role}) has no {call_field} in its recorded "
                f"selection, contradicting supplied {call_field}={supplied_ref.key}.",
                recipientAgentId=agent_id,
            )
        if supplied_ref != expected_ref:
            raise _not_found(
                f"Agent {agent_id} ({recorded_role}) is bound to {expected_ref.key}, which "
                f"contradicts supplied {call_field}={supplied_ref.key}.",
                recipientAgentId=agent_id,
            )


def _unfinished_start(recipient: _Recipient) -> _Refused | None:
    status = recipient.receipt.get("status")
    if status not in _UNFINISHED_START_STATUSES:
        return None
    # The first message may still be waiting for the host to open the agent.
    return _Refused(
        "recipient-busy",
        f"Agent {recipient.agent_id} is not ready for a message: its start has not finished "
        f"(execution status {status}).",
        "The message is held and delivered once the start of that agent has answered "
        "running; nothing has to be sent again.",
        recipientAgentId=recipient.agent_id,
        holdReason="start-unfinished",
    )


def _not_found(detail: str, **fields: Any) -> _Refused:
    return _Refused(
        "recipient-not-found",
        detail,
        "Address a role agent that this AR line launched: by the agent id a start returned, or "
        "by its role and task references.",
        **fields,
    )


def _archived(agent_id: str) -> _Refused:
    return _Refused(
        "recipient-archived",
        f"Agent {agent_id} is archived. A message never un-archives an agent.",
        f"Start the role again with {ROLE_START_TOOL} if the work continues, or ask the "
        "parent with role_message on agents-remember-task; without a parent, ask the "
        "developer in your own chat.",
        recipientAgentId=agent_id,
    )


def _recipient_by_id(config: McpRuntimeConfig, call: RoleMessageCall) -> _Recipient:
    """The execution of this line whose receipt records exactly this agent id."""

    agent_id = call.agent_id or ""
    if not is_minted_agent_id(agent_id):
        # The runtime resolves id prefixes and titles; only an id AR minted is passed to it.
        raise _not_found(
            f"{agent_id!r} is not an agent id: AR agent ids are UUIDs. A role name or a title is "
            "never an id; address a role with role and task references instead."
        )
    found: dict[str, Any] | None = None
    for path, receipt in _line_receipts(config):
        if receipt.get("agentId") == agent_id:
            found = receipt
            if path.parent.name != "history":
                break
    if found is None:
        raise _not_found(
            f"No role execution of this AR line records agent {agent_id}.",
            recipientAgentId=agent_id,
        )
    return _Recipient(agent_id, found)


def is_minted_agent_id(value: str) -> bool:
    """Whether this is a full UUID in the form written to a launch receipt."""
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _line_receipts(config: McpRuntimeConfig) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Every readable execution receipt of this line, current ones and archived ones."""

    coordination = config.coordination_root
    roots = [coordination / "notes" / "reports" / EXECUTIONS_DIRECTORY]
    roots.extend(sorted((coordination / "tasks").glob(f"**/notes/reports/{EXECUTIONS_DIRECTORY}")))
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.json")):
            if "message-bindings" in path.relative_to(root).parts:
                continue
            receipt = _readable_receipt(path)
            if receipt is not None:
                yield path, receipt


def _receipt_path_by_agent_id(config: McpRuntimeConfig, agent_id: str) -> Path | None:
    """The current (else first archived) receipt path for one agent id on this line."""

    fallback: Path | None = None
    for path, receipt in _line_receipts(config):
        if receipt.get("agentId") == agent_id:
            if path.parent.name != "history":
                return path
            fallback = fallback or path
    return fallback


def _readable_receipt(path: Path) -> dict[str, Any] | None:
    try:
        return _read_receipt(path)
    except HTTPException:
        return None


def _store_candidates(
    config: McpRuntimeConfig, call: RoleMessageCall, agent_id: str
) -> list[tuple[Path, dict[str, Any]]]:
    """Candidate current receipts for one recipient store, by id whenever agent_id is supplied."""

    if call.agent_id is not None or call.role is None:
        # A history receipt never owns the current store.
        return [
            (path, receipt)
            for path, receipt in _line_receipts(config)
            if path.parent.name != "history" and receipt.get("agentId") == agent_id
        ]
    try:
        selection = RoleSelection.model_validate(
            {
                "role": call.role,
                "sprintDocumentRef": call.sprint_document_ref,
                "masterDocumentRef": call.master_document_ref,
                "taskDocumentRef": call.task_document_ref,
            }
        )
        if selection.role in TASKLESS_ROLES:
            return _taskless_execution_receipts(config, selection)
        path = _receipt_path(config, selection)
        receipt = _read_receipt(path)
        return [(path, receipt)] if receipt is not None else []
    except (ValueError, TaskDocumentRefError, HTTPException):
        return []


def _locate_recipient_store(
    config: McpRuntimeConfig,
    call: RoleMessageCall,
    agent_id: str,
    *,
    selected: _Recipient | None = None,
) -> tuple[Path, dict[str, Any], str] | None:
    """Find the current store and keep the launch generation selected by this send."""

    for path, receipt in _store_candidates(config, call, agent_id):
        if receipt.get("agentId") != agent_id:
            continue
        if selected is not None:
            _check_store_selection(path, selected, receipt)
        workspace = receipt.get("workspace")
        folder = workspace.get("path") if isinstance(workspace, dict) else None
        if isinstance(folder, str) and folder:
            return path, receipt, folder
    return None


def _check_store_selection(path: Path, selected: _Recipient, receipt: dict[str, Any]) -> None:
    prior = held_seat_ref(path, selected.receipt)
    current = held_seat_ref(path, receipt)
    if (prior.agent_id, prior.request_id, prior.workspace) != (
        current.agent_id,
        current.request_id,
        current.workspace,
    ):
        raise HeldSeatClosed(prior.agent_id, "receipt-moved")
    if prior.generation != current.generation:
        raise HeldSeatClosed(prior.agent_id, "generation-changed")


def _recipient_by_selection(
    config: McpRuntimeConfig, call: RoleMessageCall, caller_id: str
) -> _Recipient:
    """The live agent of the selection's executions; several live agents are never chosen among.

    A task-bound selection has one current execution; its agent is the recipient when it is live,
    and otherwise the most recent earlier execution whose agent is live -- except on a leaf's
    seat, where two live agents refuse with both ids instead (MIK-R100 rule 9: there is one
    resolver). A taskless role can have several live agents; then the recipient is ambiguous.
    Of a taskless role every execution that is not already stopped or rejected is asked about;
    when there are more of those than are asked about, the address is ambiguous as well. The
    caller's own execution is no candidate: a role address means another agent of that role.
    """

    try:
        selection = RoleSelection.model_validate(
            {
                "role": call.role,
                "sprintDocumentRef": call.sprint_document_ref,
                "masterDocumentRef": call.master_document_ref,
                "taskDocumentRef": call.task_document_ref,
            }
        )
        resolve_role_launch_context(config, selection)
        receipts = _selection_receipts(config, selection)
    except (ValidationError, ValueError, TaskDocumentRefError, HTTPException) as error:
        detail = error.detail if isinstance(error, HTTPException) else error
        raise _not_found(f"The recipient selection cannot be resolved: {detail}") from error
    taskless = selection.role in TASKLESS_ROLES
    own = [r for r in receipts if r.get("agentId") == caller_id]
    receipts = [r for r in receipts if r.get("agentId") != caller_id]
    if taskless:
        # An execution already stopped or rejected has no live agent to ask about.
        receipts = [r for r in receipts if r.get("status") not in _NO_AGENT_STATUSES]
    leaf_seat = not taskless and selection.role in LEAF_ROLES
    live, archived = _live_agents(
        config, receipts[:_CANDIDATE_LIMIT], first_only=not taskless and not leaf_seat
    )
    cut = taskless and len(receipts) > _CANDIDATE_LIMIT
    if len(live) > 1 or cut:
        ids = [recipient.agent_id for recipient in live]
        listed = f"{len(ids)} live {selection.role} agents match: {', '.join(ids)}."
        if cut:
            listed = (
                f"{len(receipts)} {selection.role} executions are not known to be stopped; only "
                f"the {_CANDIDATE_LIMIT} most recent were asked about, so the list was cut. Of "
                f"those, {len(ids)} are live{': ' + ', '.join(ids) if ids else ''}."
            )
        raise _Refused(
            "recipient-ambiguous",
            f"{listed} The tool never picks one.",
            "Send the message again addressed to the recipient by agent_id.",
            candidateAgentIds=ids,
        )
    if live:
        return live[0]
    if archived is not None:
        raise _archived(archived)
    other = " other than the calling agent" if own else ""
    raise _not_found(f"No live {selection.role} agent{other} is recorded for this selection.")


def _selection_receipts(config: McpRuntimeConfig, selection: RoleSelection) -> list[dict[str, Any]]:
    """The selection's executions, the current one first, then earlier ones newest first."""

    if selection.role == "investigator" and investigator_has_document(selection):
        return open_investigator_receipts(config, selection)
    if selection.role in TASKLESS_ROLES:
        return [receipt for _path, receipt in _taskless_execution_receipts(config, selection)]
    path = _receipt_path(config, selection)
    current = _read_receipt(path)
    expected = selection_binding(selection)
    earlier = [
        receipt
        for receipt in map(_readable_receipt, (path.parent / "history").glob("*.json"))
        if receipt is not None and receipt.get("selection") == expected
    ]
    earlier.sort(key=lambda receipt: str(receipt.get("createdAt", "")), reverse=True)
    return [*([current] if current is not None else []), *earlier]
