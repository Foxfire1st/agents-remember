"""The role-start tool answer projected from its durable execution receipt."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from agents_remember.cli.dashboard_address import chat_address_for, dashboard_address_for
from agents_remember.cli.paseo_role_caller import _host_unreachable
from agents_remember.cli.role_instructions import launch_choice_metadata
from agents_remember.cli.role_launch_preparation import ROLE_START_TOOL
from agents_remember.cli.role_launch_receipts import (
    _public_execution,
    _read_receipt,
    _receipt_path,
    second_copy_loaded,
)
from agents_remember.cli.role_message_delivery import _Refused
from agents_remember.cli.role_step_up import step_up_note
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import host_port
from agents_remember.models.role_identity import TASKLESS_ROLES
from agents_remember.models.role_launcher import RoleDispatchRequest


def _bootstrap_start_fields(
    config: McpRuntimeConfig, result: dict[str, Any], agent_id: Any, launch: str
) -> None:
    # MIK-R196 rule 1: answer with the seat's identity and live dashboard address.
    result.update(dashboard_address_for(config))
    result.update(chat_address_for(config, agent_id))
    if launch != "running":
        return
    address = result.get("dashboardAddress")
    result["nextAction"] = (
        f"Open {address} and continue the setup with this seat in the chat it lists; "
        "the call started no task and no other role."
        if address
        else (
            "The dashboard could not be started, so this answer names no address to open: "
            f"{result.get('dashboardAddressDetail')}. Start the dashboard, then open this "
            "answer's seat in the chat the dashboard lists."
        )
    )


def started_answer(config: McpRuntimeConfig, request: RoleDispatchRequest) -> dict[str, Any]:
    """The tool's answer, read from the receipt the start path wrote for this request."""
    try:
        receipt = _read_receipt(
            _receipt_path(
                config,
                request,
                request.request_id if request.role in TASKLESS_ROLES else None,
            )
        )
    except HTTPException as error:
        raise _launch_refused(str(error.detail)) from error
    if receipt is None or receipt.get("requestId") != str(request.request_id):
        raise _launch_refused("The start was answered but its receipt cannot be read back.")
    from agents_remember.cli.pipeline.seat_store import (  # noqa: PLC0415
        is_guided_pipeline_receipt,
    )

    execution = str(receipt.get("status"))
    agent_id = _started_agent_id(receipt)
    pipeline_seat = is_guided_pipeline_receipt(receipt)
    if execution == "stopped" and pipeline_seat:
        raise _launch_refused(
            f"Guided-pipeline Curator agent {agent_id} is retired/stopped; "
            "start a fresh seat with a new request id."
        )
    if execution == "stopped" and isinstance(agent_id, str):
        _refuse_agent_that_is_gone(config, agent_id, execution)
    launch = (
        "rejected"
        if execution == "rejected"
        else "unknown"
        if execution in {"starting", "unknown"}
        else "held"
        if execution == "held"
        else execution
        if pipeline_seat and execution in {"completed", "failed"}
        else "running"
    )
    report = receipt.get("report")
    artifact = receipt.get("handoverArtifact")
    next_action = _start_next_action(launch, receipt)
    result = {
        "ok": launch in {"running", "completed"},
        "status": launch,
        "detail": str(receipt.get("detail") or "")
        + _projects_preparation_note(receipt)
        + step_up_note(receipt),
        **({"stepUp": receipt["stepUp"]} if receipt.get("stepUp") else {}),
        "requestId": str(request.request_id),
        "role": request.role,
        "agentId": agent_id,
        "secondCopyLoaded": second_copy_loaded(receipt),
        "parentAgentId": receipt.get("parentAgentId"),
        "reportPath": report.get("path") if isinstance(report, dict) else None,
        "handoverArtifactPath": artifact.get("path") if isinstance(artifact, dict) else None,
        "handoverFilePath": (
            receipt["handoverFile"].get("path")
            if isinstance(receipt.get("handoverFile"), dict)
            else None
        ),
        "executionStatus": execution,
        **({"preparation": receipt["preparation"]} if "preparation" in receipt else {}),
        "choices": launch_choice_metadata(receipt.get("choices", {})),
        **(
            {"taskDocumentFiles": receipt["taskDocumentFiles"]}
            if receipt.get("taskDocumentFiles")
            else {}
        ),
        **({"warning": warning} if (warning := _start_warning(receipt)) else {}),
        **({"nextAction": next_action} if next_action else {}),
    }
    if request.role == "bootstrap":
        _bootstrap_start_fields(config, result, agent_id, launch)
    return result


def _start_next_action(launch: str, receipt: dict[str, Any]) -> str | None:
    if launch == "rejected" and _public_execution(receipt).get("canRetry") is True:
        return (
            f"Resolve the reason in detail, then call {ROLE_START_TOOL} again with the "
            "same request id and selection, including the same step-up reason and overrides; "
            "it repeats the saved call for this empty seat."
        )
    return {
        "running": None,
        "completed": (
            "The guided-pipeline Curator seat completed; inspect its canonical report or replace "
            "explicitly with replacesAgentId."
        ),
        "failed": (
            "The guided-pipeline Curator seat failed; inspect its canonical report, retire it, "
            "or replace explicitly with replacesAgentId."
        ),
        "held": "The seat is held and takes its first turn with the first message addressed to it; no new start is needed.",
        "rejected": "The launch is closed and agentId names no agent that can be used. Resolve the reason in detail, then start again with a new request id.",
        "unknown": f"Call {ROLE_START_TOOL} again with the same request id and selection: it reconciles the same agent and never creates a second.",
    }[launch]


def _launch_refused(detail: str) -> _Refused:
    return _Refused(
        "launch-refused",
        detail,
        "Resolve the reason named in detail; repeat the same request id only for the same "
        "selection and override.",
    )


def _projects_preparation_note(receipt: dict[str, Any]) -> str:
    preparation = receipt.get("preparation")
    if isinstance(preparation, dict) and preparation.get("workspace") == "opened":
        return " Projects workspace was opened; the host does not report whether it was created."
    return ""


def _start_warning(receipt: dict[str, Any]) -> str:
    preparation = receipt.get("preparation")
    briefs_problem = preparation.get("briefsProblem") if isinstance(preparation, dict) else None
    return " ".join(
        warning
        for warning in (receipt.get("warning"), briefs_problem)
        if isinstance(warning, str) and warning
    )


def _started_agent_id(receipt: dict[str, Any]) -> str | None:
    """The agent a saved receipt's execution names, as _public_execution reports it."""

    reference = receipt.get("execution")
    if isinstance(reference, dict):
        agent_id = reference.get("agentId")
        if isinstance(agent_id, str) and agent_id:
            return agent_id
    agent_id = receipt.get("agentId")
    return agent_id if isinstance(agent_id, str) and agent_id else None


def _refuse_agent_that_is_gone(config: McpRuntimeConfig, agent_id: str, execution: str) -> None:
    """Refuse the repeat of a request whose agent is archived or unknown to the host.

    A ``stopped`` execution can also be one whose last turn was cancelled; that agent is live and
    the repeat answers ``running`` for it. Which of the two it is, the host says: one read.
    """

    reading = host_port().read_seat(config, agent_id)
    if not reading.reachable:
        raise _host_unreachable(
            f"{reading.unreachable_reason} Whether agent {agent_id} of this request still "
            "exists could not be read."
        )
    if reading.found and not reading.archived:
        return
    state = "is archived" if reading.found else "is unknown to the host"
    raise _Refused(
        "launch-refused",
        f"Agent {agent_id} of this request {state}; a repeat of the request id does not bring "
        "it back.",
        "Start again with a new request id.",
        agentId=agent_id,
        executionStatus=execution,
    )
