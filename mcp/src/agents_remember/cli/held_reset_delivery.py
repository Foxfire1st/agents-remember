"""Enroll limited holds and deliver due recipients through the ordinary ordered claim."""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from agents_remember.cli.held_reset_adoption import adopt_held_resets
from agents_remember.cli.role_held_messages import apply_drain_to_receipt, drain_held
from agents_remember.cli.role_held_migration import (
    has_pending_migration,
    pending_migration_source,
    recover_held_store_migration,
)
from agents_remember.cli.role_held_store import (
    HeldSeatRef,
    held_seat_ref,
    receipt_is_closed,
)
from agents_remember.cli.role_launch_receipts import _read_receipt
from agents_remember.controlplane.held_reset_index import HeldResetIndex, ResetTarget
from agents_remember.controlplane.held_store_layout import (
    _read_store_file,
    _store_endpoints,
    hold_message,
    note_held_receipt,
    read_waiting_rows,
    store_path_for,
)
from agents_remember.errors import AuthorityError
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.serving.held_reset_scheduler import ResetAttempt, ResetDeliveryPorts

if TYPE_CHECKING:
    from agents_remember.controlplane.held_reset_index import ResetEntry
    from agents_remember.controlplane.held_store_layout import HeldMessage
    from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig

logger = logging.getLogger(__name__)


def hold_at_receipt(
    config: McpRuntimeConfig,
    receipt_path: Path,
    workspace_path: str | Path,
    agent_id: str,
    message: HeldMessage,
) -> dict[str, Any]:
    """Take a native hold, publishing a known reset before putting its row on disk."""

    def schedule(until: str) -> None:
        target = ResetTarget(
            agent_id, receipt_path, Path(workspace_path), datetime.fromisoformat(until)
        )
        HeldResetIndex(config.coordination_root).schedule(target)

    taken = hold_message(workspace_path, agent_id, message, before_commit=schedule)
    note_held_receipt(config, receipt_path)
    return taken


def _earliest_reset_target(
    receipt_path: Path, folder: str, agent_id: str
) -> tuple[ResetTarget | None, bool]:
    rows, complete = read_waiting_rows(folder, agent_id)
    if not complete:
        return None, False
    resets = [
        datetime.fromisoformat(row["limitedUntil"])
        for row in rows
        if isinstance(row.get("limitedUntil"), str) and row["limitedUntil"]
    ]
    return (
        ResetTarget(agent_id, receipt_path, Path(folder), min(resets)) if resets else None
    ), True


def _recover_reset_migration(
    config: McpRuntimeConfig, target: ResetTarget, receipt: dict[str, Any]
) -> tuple[dict[str, Any] | None, bool]:
    if not has_pending_migration(receipt):
        return receipt, True
    try:
        source_id = pending_migration_source(receipt)
    except AuthorityError:
        source_id = None
    if source_id != target.agent_id and receipt.get("agentId") != target.agent_id:
        return receipt, True
    try:
        recover_held_store_migration(held_seat_ref(target.receipt_path, receipt), config=config)
        return _read_receipt(target.receipt_path), True
    except (OSError, ValueError, HTTPException):
        logger.exception(
            "Could not recover held-store migration for reset agent %s", target.agent_id
        )
        return None, False


def _rekey_or_retire_moved(
    config: McpRuntimeConfig, target: ResetTarget, receipt: dict[str, Any]
) -> ResetAttempt:
    if not receipt_is_closed(receipt) and has_pending_migration(receipt):
        return ResetAttempt(attempted=False, gone=False)
    endpoints = _store_endpoints(receipt)
    if endpoints is not None and not receipt_is_closed(receipt):
        rekey, complete = _earliest_reset_target(target.receipt_path, endpoints[0], endpoints[1])
        if not complete:
            return ResetAttempt(attempted=False, gone=False)
        if rekey is not None:
            HeldResetIndex(config.coordination_root).enroll([rekey])
    return ResetAttempt(attempted=False, gone=True)


def _apply_reset_drain(
    target: ResetTarget, ref: HeldSeatRef, outcome: dict[str, Any]
) -> ResetAttempt:
    if outcome.get("outcome") in {
        "delivered",
        "opened",
        "recipient-gone",
        "seat-lost",
        "partially-delivered",
    }:
        live_id = str(outcome.get("liveAgentId") or ref.agent_id)
        apply_ref = (
            ref
            if live_id == ref.agent_id
            else HeldSeatRef(
                ref.receipt_path, ref.request_id, live_id, ref.workspace, ref.generation
            )
        )
        if not apply_drain_to_receipt(target.receipt_path, outcome, expected=apply_ref):
            return ResetAttempt(attempted=True, delivered=False)
    return ResetAttempt(attempted=True, delivered=outcome.get("outcome") in {"delivered", "opened"})


def drain_reset_entry(config: McpRuntimeConfig, entry: ResetEntry) -> ResetAttempt:
    """Try the indexed receipt once, with the same checks and acknowledgement as other drains."""
    target = entry.target
    try:
        receipt = _read_receipt(target.receipt_path)
    except HTTPException:
        logger.exception("Could not read the reset receipt for agent %s", target.agent_id)
        return ResetAttempt(attempted=False)
    if receipt is not None:
        receipt, recovered = _recover_reset_migration(config, target, receipt)
        if not recovered:
            return ResetAttempt(attempted=False)
    if receipt is None:
        return ResetAttempt(attempted=False, gone=True)
    moved = _store_endpoints(receipt) != (str(target.workspace_path), target.agent_id)
    try:
        if moved:
            return _rekey_or_retire_moved(config, target, receipt)
        ref = held_seat_ref(target.receipt_path, receipt)
        outcome = drain_held(config, target.receipt_path, receipt)
        return _apply_reset_drain(target, ref, outcome)
    except (OSError, sqlite3.Error, ValueError, HTTPException):
        logger.exception(
            "Could not deliver waiting messages for agent %s at reset", target.agent_id
        )
        return ResetAttempt(attempted=not moved, gone=False)


def _inspect_reset_pending(target: ResetTarget) -> tuple[bool, ResetTarget | None]:
    with exclusive_file_lock(target.receipt_path, "role execution receipt"):
        receipt = _read_receipt(target.receipt_path)
        if receipt is None or receipt_is_closed(receipt):
            return False, None
        if has_pending_migration(receipt):
            return True, None
        endpoints = _store_endpoints(receipt)
        if endpoints is None:
            return False, None
        if endpoints[1] != target.agent_id:
            rekey, complete = _earliest_reset_target(
                target.receipt_path, endpoints[0], endpoints[1]
            )
            return (True, None) if not complete else (False, rekey)
        path = store_path_for(endpoints[0], endpoints[1])
        pending = (
            bool(
                (store := _read_store_file(path, endpoints[1]))["messages"]
                or store.get("pendingLines")
            )
            if path.exists()
            else False
        )
        return pending, None


def finish_reset_entry(
    index: HeldResetIndex, entry: ResetEntry, result: ResetAttempt, retry_at: datetime
) -> None:
    """Reclaim only a proved empty wait under the receipt lock without touching obsolete store locks."""
    target = entry.target
    if result.gone:
        index.finish(entry, None)
        return
    try:
        pending, rekey_target = _inspect_reset_pending(target)
        if rekey_target is not None:
            index.enroll([rekey_target])
    except (OSError, sqlite3.Error, ValueError, HTTPException):
        logger.exception("Could not confirm waiting messages for agent %s", target.agent_id)
        index.finish(entry, retry_at)
        return
    index.finish(entry, retry_at if pending else None)


def _attempt(
    config: McpRuntimeConfig, index: HeldResetIndex, entry: ResetEntry, retry_at: datetime
) -> ResetAttempt:
    result = drain_reset_entry(config, entry)
    finish_reset_entry(index, entry, result, retry_at)
    return result


def reset_delivery_ports(config: McpRuntimeConfig) -> ResetDeliveryPorts:
    return ResetDeliveryPorts(partial(adopt_held_resets, config), partial(_attempt, config))
