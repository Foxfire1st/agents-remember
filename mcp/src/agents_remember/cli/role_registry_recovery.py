"""What the launch receipts say about role seats, for healing the host's seat registry."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agents_remember.cli.paseo_role_recipients import _line_receipts, is_minted_agent_id
from agents_remember.cli.pipeline.process_control import check_process_liveness
from agents_remember.cli.pipeline.seat_store import (
    is_guided_pipeline_receipt,
    is_stranded_starting_receipt,
)
from agents_remember.cli.role_activity import _role_agent_facts, receipt_role_agent
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import RegistrationFacts, SeatRegistration
from agents_remember.models.role_launcher import RoleSelection
from agents_remember.models.task_document import RESOLVED_MASTER_ROW_STATUSES
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks.document_refs import TaskDocumentRefError, TaskDocumentTopology
from agents_remember.tasks.store import read_task_doc


@dataclass(frozen=True, slots=True)
class DetachedRegistrationFacts(RegistrationFacts):
    """Receipt facts carrying verified live detached (host-free) seat IDs."""

    detached: frozenset[str] = frozenset()


def is_live_detached_pipeline_receipt(path: Path, receipt: Mapping[str, Any]) -> bool:
    """Explicit positive allowlist for live detached guided-pipeline Curator seats."""
    agent_id = receipt.get("agentId")
    archive = receipt.get("leafArchive")
    if (
        path.parent.name == "history"
        or not is_guided_pipeline_receipt(receipt)
        or receipt.get("hostAgentExists") is True
        or not isinstance(agent_id, str)
        or not is_minted_agent_id(agent_id)
        or isinstance(receipt.get("retiredBy"), dict)
        or (isinstance(archive, dict) and archive.get("closing") is True)
    ):
        return False
    status = receipt.get("status")
    if status in {"held", "completed"}:
        return True
    if status == "starting":
        return not is_stranded_starting_receipt(receipt)
    return status == "running" and check_process_liveness(receipt.get("pipelineProcess")) == "alive"


def _task_is_active(
    topology: TaskDocumentTopology,
    selection: RoleSelection,
    cache: dict[TaskDocumentRef, bool],
) -> bool:
    ref = (
        selection.task_document_ref
        or selection.master_document_ref
        or selection.sprint_document_ref
    )
    if ref is None:
        return False
    if ref not in cache:
        try:
            doc = read_task_doc(topology.path_for_ref(ref))
        except (OSError, ValueError, TaskDocumentRefError):
            cache[ref] = False
        else:
            cache[ref] = doc.status not in RESOLVED_MASTER_ROW_STATUSES
    return cache[ref]


def registration_facts(
    config: McpRuntimeConfig, known: set[str], find_active: bool
) -> RegistrationFacts:
    """What the line's launch receipts say about each minted seat, for the host registry heal.

    A current receipt's registration wins over a history receipt's. With ``find_active``, seats
    the host does not know yet are named when their task is not resolved.
    """

    registrations: dict[str, SeatRegistration] = {}
    in_flight: set[str] = set()
    active: set[str] = set()
    detached: set[str] = set()
    topology = TaskDocumentTopology(config.coordination_root)
    active_tasks: dict[TaskDocumentRef, bool] = {}
    for path, receipt in _line_receipts(config):
        agent_id = receipt.get("agentId")
        if not isinstance(agent_id, str) or not is_minted_agent_id(agent_id):
            continue
        is_pipeline = is_guided_pipeline_receipt(receipt)
        if is_pipeline:
            if is_live_detached_pipeline_receipt(path, receipt):
                in_flight.add(agent_id)
                detached.add(agent_id)
        elif receipt.get("status") == "starting" or isinstance(receipt.get("replayRequest"), dict):
            in_flight.add(agent_id)
        try:
            identity = receipt_role_agent(receipt)
        except ValidationError:
            continue
        if identity is None:
            continue
        selection, _, report = identity
        registration = _role_agent_facts(selection, report)
        if path.parent.name != "history" or agent_id not in registrations:
            registrations[agent_id] = registration
        if (
            find_active
            and (not is_pipeline or receipt.get("hostAgentExists") is True)
            and agent_id not in known
            and _task_is_active(topology, selection, active_tasks)
        ):
            active.add(agent_id)
    return DetachedRegistrationFacts(
        registrations, frozenset(in_flight), frozenset(active), frozenset(detached)
    )
