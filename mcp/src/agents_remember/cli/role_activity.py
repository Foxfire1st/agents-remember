"""Publish role identity before the host can emit that role's first event."""

from __future__ import annotations

from typing import Any

from agents_remember.kernel.primitives.runtime_config import (
    McpRuntimeConfig,
    configured_paseo_runtime,
)
from agents_remember.models.host.port import ResumeOutcome, SeatRegistration, host_port
from agents_remember.models.role_launcher import RoleSelection
from agents_remember.serving.paseo.paseo_plugin_files import unpublish_role_agent


def publish_role_agent_for_plugin(
    config: McpRuntimeConfig,
    request: RoleSelection,
    agent_id: str,
    report_path: str | None,
) -> bool:
    """Publish the started agent's facts for the rule-11 plugin (MIK-R117).

    Best-effort: without a configured runtime home, without a report path,
    or on any filesystem trouble the start still succeeds and the agent is
    simply silent to the plugin. A repeat start republishes the same record.
    """
    if not report_path:
        return False
    return host_port().register_seat(config, agent_id, _role_agent_facts(request, report_path))


def _role_agent_facts(selection: RoleSelection, report_path: str) -> SeatRegistration:
    reference = (
        selection.task_document_ref
        or selection.master_document_ref
        or selection.sprint_document_ref
    )
    return SeatRegistration(
        role=selection.role,
        task=reference.key if reference is not None else "Projects",
        report_path=report_path,
    )


def receipt_role_agent(
    receipt: dict[str, Any],
) -> tuple[RoleSelection, str, str] | None:
    """Extract the identity and report path used to publish a launch receipt."""
    selection = RoleSelection.model_validate(receipt.get("selection"))
    report = receipt.get("report")
    path = report.get("path") if isinstance(report, dict) else None
    agent_id = receipt.get("agentId")
    if not isinstance(agent_id, str) or not isinstance(path, str) or not path:
        return None
    return selection, agent_id, path


def publish_receipt_role_agent(config: McpRuntimeConfig, receipt: dict[str, Any]) -> bool:
    identity = receipt_role_agent(receipt)
    return identity is not None and publish_role_agent_for_plugin(config, *identity)


def unpublish_receipt_role_agent(config: McpRuntimeConfig, agent_id: str | None) -> bool:
    """Best-effort removal of a retired seat from the Paseo plug-in role registry."""
    if not isinstance(agent_id, str) or not agent_id:
        return False
    try:
        runtime = configured_paseo_runtime(config)
    except Exception:
        return False
    if runtime is None:
        return False
    return unpublish_role_agent(runtime.home, agent_id)


def resume_role_agent(config: McpRuntimeConfig, receipt: dict[str, Any]) -> ResumeOutcome:
    """Restore a role's identity before opening its host session again."""
    publish_receipt_role_agent(config, receipt)
    return host_port().resume_seat(config, receipt["agentId"])
