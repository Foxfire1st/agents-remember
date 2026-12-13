"""Crash-safe held-message store migration, opening commit, and recovery helpers."""

from __future__ import annotations

import logging
import sqlite3
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from agents_remember.cli.role_held_store import (
    CLOSURES,
    MIGRATION,
    PENDING_RETRY,
    PENDING_RETRY_AGENT_ID,
    HeldSeatRef,
    HeldStoreSettlement,
    MigrationPostWork,
    _batch_store,
    _closed_messages,
    _current,
    _is_same_request_binding_retry,
    _merge_pending_lines,
    _regular_file,
    _settlement_store,
    _store_lock,
    _validate_store_parent,
    held_seat_ref,
    open_held_store,
    receipt_generation,
    receipt_is_closed,
    settle_held_store,
)
from agents_remember.controlplane.held_reset_index import HeldResetIndex, ResetTarget
from agents_remember.controlplane.held_store_layout import (
    _blank_store,
    _write_store_file,
    note_held_receipt,
    read_waiting_rows,
    record_lines,
    waiting_total,
)
from agents_remember.errors import AuthorityError
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.role_launch import LaunchOutcome

logger = logging.getLogger(__name__)

_OPENING_REASONS = frozenset({"held-seat-unopened", "start-unfinished"})
_MIGRATION_PHASES = frozenset(
    {"pending-copy", "pending-unlink", "pending-reset-rekey", "pending-closure-unlink"}
)
_FILE_WORK_PHASES = frozenset({"pending-copy", "pending-unlink"})
_CONFLICT_KEYS = (
    "text",
    "senderLine",
    "senderAgentId",
    "takenAt",
    "attemptedMessageId",
    "limitedUntil",
    "permission",
)


class PendingRetryOverwriteError(AuthorityError):
    """Refusal raised when a receipt already tracks a different pending retry agent ID."""

    def __init__(self, existing_retry_id: str, incoming_retry_id: str) -> None:
        self.existing_retry_id = existing_retry_id
        self.incoming_retry_id = incoming_retry_id
        super().__init__(
            f"Receipt already tracks pending retry agent {existing_retry_id}; "
            f"refusing to overwrite with {incoming_retry_id}."
        )


@dataclass(frozen=True, slots=True)
class MigrationIntent:
    source_id: str
    target_id: str
    generation: int
    claim: str | None
    survivor_ids: tuple[str, ...]
    delivered_ids: tuple[str, ...]
    reset_rekey_pending: bool
    phase: str


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _valid_uuid(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return value if str(uuid.UUID(value)) == value else None
    except ValueError:
        return None


def _string_tuple(raw: object, field_name: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(item, str) and item for item in raw):
        raise AuthorityError(f"The held-message migration field {field_name} is malformed.")
    return tuple(raw)


def is_same_request_binding_retry_moved(
    stale: Mapping[str, Any], fresh: Mapping[str, Any] | None
) -> bool:
    """Whether ``fresh`` is a live same-request, same-generation, same-workspace binding retry."""
    if fresh is None or receipt_is_closed(fresh):
        return False
    old_id, new_id = stale.get("agentId"), fresh.get("agentId")
    stale_ws, fresh_ws = stale.get("workspace"), fresh.get("workspace")
    stale_folder = stale_ws.get("path") if isinstance(stale_ws, dict) else None
    fresh_folder = fresh_ws.get("path") if isinstance(fresh_ws, dict) else None
    same_context = (
        isinstance(old_id, str)
        and isinstance(new_id, str)
        and old_id != new_id
        and stale.get("requestId") == fresh.get("requestId")
        and receipt_generation(stale) == receipt_generation(fresh)
        and isinstance(stale_folder, str)
        and bool(stale_folder)
        and stale_folder == fresh_folder
    )
    if not same_context:
        return False
    if _is_same_request_binding_retry(stale, fresh):
        return True
    raw_migration = fresh.get(MIGRATION)
    return (
        isinstance(raw_migration, dict)
        and raw_migration.get("from") == old_id
        and raw_migration.get("to") == new_id
        and raw_migration.get("generation") == receipt_generation(fresh)
    )


def has_pending_migration(receipt: Mapping[str, Any] | None) -> bool:
    """Whether ``receipt`` carries an incomplete crash-safe store migration."""
    if not isinstance(receipt, Mapping):
        return False
    raw = receipt.get(MIGRATION)
    return isinstance(raw, dict) and raw.get("phase") in _MIGRATION_PHASES


def has_pending_file_work(receipt: Mapping[str, Any] | None) -> bool:
    """Whether ``receipt`` carries a migration whose store copy/prune or unlink has not finished."""
    if not isinstance(receipt, Mapping):
        return False
    raw = receipt.get(MIGRATION)
    return isinstance(raw, dict) and raw.get("phase") in _FILE_WORK_PHASES


def parse_migration_intent(receipt: Mapping[str, Any]) -> MigrationIntent | None:
    """Parse and validate a receipt's ``heldStoreMigration`` intent (fail closed on corruption)."""
    raw = receipt.get(MIGRATION)
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise AuthorityError("The held-message migration record is malformed.")
    source_id = _valid_uuid(raw.get("from"))
    target_id = _valid_uuid(raw.get("to"))
    generation = raw.get("generation")
    phase = raw.get("phase")
    claim = raw.get("claim")
    if (
        source_id is None
        or target_id is None
        or not isinstance(generation, int)
        or isinstance(generation, bool)
        or phase not in _MIGRATION_PHASES
        or (claim is not None and (not isinstance(claim, str) or not claim))
    ):
        raise AuthorityError("The held-message migration record is malformed.")
    if target_id != receipt.get("agentId"):
        raise AuthorityError(
            "The held-message migration target disagrees with the receipt agentId."
        )
    if generation != receipt_generation(receipt):
        raise AuthorityError(
            "The held-message migration generation disagrees with the receipt generation."
        )
    delivered = _string_tuple(raw.get("deliveredIds", []), "deliveredIds")
    survivors = _string_tuple(raw.get("survivorIds", []), "survivorIds")
    return MigrationIntent(
        source_id=source_id,
        target_id=target_id,
        generation=generation,
        claim=claim,
        survivor_ids=survivors,
        delivered_ids=delivered,
        reset_rekey_pending=raw.get("resetRekeyPending") is True,
        phase=phase,
    )


def pending_migration_source(receipt: Mapping[str, Any] | None) -> str | None:
    """The source agent ID named by a cross-ID pending migration, or ``None``."""
    if not isinstance(receipt, Mapping):
        return None
    intent = parse_migration_intent(receipt)
    if intent is None or intent.source_id == intent.target_id:
        return None
    return intent.source_id


def record_pending_retry_agent(
    ref: HeldSeatRef, retry_agent_id: str, *, claim: str | None = None
) -> None:
    """Persist ``pendingRetryAgentId`` under lock before invoking attempt 2 on the host."""
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    if _valid_uuid(retry_agent_id) is None:
        raise AuthorityError("The pending retry agent ID is not a minted UUID.")
    with open_held_store(ref) as transaction:
        current = transaction.receipt
        existing = current.get(PENDING_RETRY_AGENT_ID)
        if isinstance(existing, str) and existing and existing != retry_agent_id:
            raise PendingRetryOverwriteError(existing, retry_agent_id)
        replay = current.get("replayRequest")
        settled_predecessor = replay.get("archiveAgentId") if isinstance(replay, dict) else None
        if (
            isinstance(settled_predecessor, str)
            and current.get("pendingArchiveAgentId") == settled_predecessor
        ):
            current.pop("pendingArchiveAgentId", None)
        current[PENDING_RETRY_AGENT_ID] = retry_agent_id
        current[PENDING_RETRY] = {
            "agentId": retry_agent_id,
            "generation": ref.generation,
            **({"claim": claim} if claim else {}),
        }
        _write_receipt(ref.receipt_path, current)


def _migration_target_reason(receipt: Mapping[str, Any]) -> str:
    return "held-seat-unopened" if receipt.get("status") == "held" else "recipient-in-turn"


def _migrated_row(row: Mapping[str, Any], *, target_reason: str) -> dict[str, Any]:
    copied = dict(row)
    if copied.get("reason") in _OPENING_REASONS:
        copied["reason"] = target_reason
    return copied


def _rows_conflict(existing: Mapping[str, Any], incoming: Mapping[str, Any]) -> bool:
    return any(existing.get(key) != incoming.get(key) for key in _CONFLICT_KEYS)


def _merge_migrated_rows(
    existing: list[dict[str, Any]], incoming: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    by_existing = {
        row["id"]: row
        for row in existing
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    ordered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in incoming:
        row_id = row.get("id")
        if not isinstance(row_id, str) or not row_id:
            raise AuthorityError("A migrated held message is missing its id.")
        if row_id in by_existing:
            if _rows_conflict(by_existing[row_id], row):
                raise AuthorityError(
                    f"Conflicting held-message payload for id {row_id} during migration."
                )
            ordered.append(by_existing[row_id])
        else:
            ordered.append(row)
        seen.add(row_id)
    for row in existing:
        row_id = row.get("id")
        if isinstance(row_id, str) and row_id not in seen:
            ordered.append(row)
            seen.add(row_id)
    return ordered


def _row_has_limited_until(rows: list[dict[str, Any]]) -> bool:
    return any(
        isinstance(row.get("limitedUntil"), str) and bool(row["limitedUntil"]) for row in rows
    )


def _verify_migration_coverage(
    intent: MigrationIntent,
    old_rows: list[dict[str, Any]],
    new_store: dict[str, Any] | None,
    merged: list[dict[str, Any]],
) -> None:
    if intent.phase == "pending-copy":
        present_ids = {row.get("id") for row in merged if isinstance(row, dict)}
        missing = [sid for sid in intent.survivor_ids if sid not in present_ids]
        if missing:
            raise AuthorityError(
                f"Migration survivor message(s) missing from both stores: {', '.join(missing)}."
            )
    elif intent.phase == "pending-unlink" and intent.source_id != intent.target_id:
        dest_rows = new_store["messages"] if new_store is not None else ()
        new_ids = {row.get("id") for row in dest_rows if isinstance(row, dict)}
        missing_dest = [sid for sid in intent.survivor_ids if sid not in new_ids]
        uncovered_old = [str(row.get("id")) for row in old_rows if row.get("id") not in new_ids]
        if missing_dest or uncovered_old:
            raise AuthorityError(
                "Migration destination store does not cover every undelivered survivor at pending-unlink."
            )


def _validate_migration_stores(
    ref: HeldSeatRef, receipt: Mapping[str, Any], intent: MigrationIntent
) -> tuple[
    HeldSeatRef,
    HeldSeatRef,
    dict[str, Any] | None,
    dict[str, Any] | None,
    list[dict[str, Any]],
    list[Any],
]:
    new_ref = HeldSeatRef(
        ref.receipt_path, ref.request_id, intent.target_id, ref.workspace, intent.generation
    )
    old_ref = HeldSeatRef(
        ref.receipt_path, ref.request_id, intent.source_id, ref.workspace, intent.generation
    )
    _validate_store_parent(old_ref)
    _validate_store_parent(new_ref)
    old_store = _settlement_store(old_ref, old_ref.store_path)
    if (
        old_store is not None
        and intent.claim is not None
        and old_store.get("deliveryClaim") is not None
        and old_store.get("deliveryClaim") != intent.claim
    ):
        raise AuthorityError(
            "The migration source store delivery claim does not match the receipt."
        )
    target_reason = _migration_target_reason(receipt)
    delivered = set(intent.delivered_ids)
    old_rows = (
        [
            _migrated_row(row, target_reason=target_reason)
            for row in old_store["messages"]
            if row.get("id") not in delivered
        ]
        if old_store is not None
        else []
    )
    if intent.source_id == intent.target_id:
        merged = old_rows
        new_store = None
        pending_lines = list(old_store.get("pendingLines", ())) if old_store is not None else []
    else:
        new_store = _settlement_store(new_ref, new_ref.store_path)
        existing_rows = list(new_store["messages"]) if new_store is not None else []
        merged = _merge_migrated_rows(existing_rows, old_rows)
        pending_lines = [
            *(list(old_store.get("pendingLines", ())) if old_store is not None else []),
            *(list(new_store.get("pendingLines", ())) if new_store is not None else []),
        ]
    _verify_migration_coverage(intent, old_rows, new_store, merged)
    return old_ref, new_ref, old_store, new_store, merged, pending_lines


def _finish_same_id_prune_locked(
    path: Path,
    receipt: dict[str, Any],
    old_ref: HeldSeatRef,
    old_store: dict[str, Any] | None,
    merged: list[dict[str, Any]],
) -> tuple[int, bool]:
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    if old_store is not None and old_ref.store_path is not None:
        _merge_pending_lines(receipt, list(old_store.get("pendingLines", ())))
        old_store["messages"] = merged
        old_store["pendingLines"] = []
        old_store.pop("deliveryClaim", None)
        old_store.pop("deliveryClaimAt", None)
        old_store.pop("deliveryClaimIds", None)
        _write_store_file(old_ref.store_path, old_store)
    receipt.pop(MIGRATION, None)
    receipt["heldWaiting"] = len(merged)
    _write_receipt(path, receipt)
    return len(merged), False


def finish_migration_copy_locked(path: Path, receipt: dict[str, Any]) -> tuple[int, bool]:
    """Complete a pending migration copy/prune + write-before-unlink under the receipt lock."""
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    intent = parse_migration_intent(receipt)
    if intent is None or intent.phase not in _FILE_WORK_PHASES:
        waiting = receipt.get("heldWaiting")
        return (waiting if isinstance(waiting, int) else 0), (
            intent is not None and intent.phase == "pending-reset-rekey"
        )
    ref = held_seat_ref(path, receipt)
    old_ref, new_ref, old_store, new_store, merged, pending_lines = _validate_migration_stores(
        ref, receipt, intent
    )
    if intent.source_id == intent.target_id:
        return _finish_same_id_prune_locked(path, receipt, old_ref, old_store, merged)
    if intent.phase == "pending-copy":
        if merged and new_ref.store_path is not None:
            target_payload = (
                dict(new_store) if new_store is not None else _blank_store(intent.target_id)
            )
            target_payload["messages"] = merged
            _write_store_file(new_ref.store_path, target_payload)
        _merge_pending_lines(receipt, pending_lines)
        receipt["heldWaiting"] = len(merged)
        receipt[MIGRATION] = {**receipt[MIGRATION], "phase": "pending-unlink"}
        # Write receipt with merged pendingLines BEFORE unlinking the source store.
        _write_receipt(path, receipt)
    if old_store is not None and old_ref.store_path is not None:
        old_ref.store_path.unlink(missing_ok=True)
    reset_pending = intent.reset_rekey_pending and _row_has_limited_until(merged)
    if reset_pending:
        receipt[MIGRATION] = {**receipt[MIGRATION], "phase": "pending-reset-rekey"}
    else:
        receipt.pop(MIGRATION, None)
    receipt["heldWaiting"] = len(merged)
    _write_receipt(path, receipt)
    return len(merged), reset_pending


def _finish_pending_closure_unlink_locked(
    ref: HeldSeatRef,
    receipt: dict[str, Any],
    intent: MigrationIntent,
    updates: Mapping[str, Any],
    remove_fields: tuple[str, ...],
) -> HeldStoreSettlement:
    """Finish unlinking closed-seat migration stores and clear ``MIGRATION`` without duplicating rows."""
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    old_ref = HeldSeatRef(
        ref.receipt_path, ref.request_id, intent.source_id, ref.workspace, intent.generation
    )
    new_ref = HeldSeatRef(
        ref.receipt_path, ref.request_id, intent.target_id, ref.workspace, intent.generation
    )
    _validate_store_parent(old_ref)
    _validate_store_parent(new_ref)
    has_new = _regular_file(new_ref.store_path)
    has_old = _regular_file(old_ref.store_path)
    removed = False
    if has_new and new_ref.store_path is not None:
        new_ref.store_path.unlink(missing_ok=True)
        removed = True
    if has_old and old_ref.store_path is not None:
        old_ref.store_path.unlink(missing_ok=True)
        removed = True
    receipt.update(
        {
            key: value
            for key, value in updates.items()
            if key not in (CLOSURES, "heldStoreGeneration", "heldWaiting", "heldMessageLines")
        }
    )
    for field in remove_fields:
        receipt.pop(field, None)
    receipt.pop(MIGRATION, None)
    receipt["heldWaiting"] = 0
    _write_receipt(ref.receipt_path, receipt, archive_update="leafArchive" in updates)
    closures = receipt.get(CLOSURES, {})
    before = closures.get(str(ref.generation), {}) if isinstance(closures, dict) else {}
    waiting = before.get("waitingMessages", ()) if isinstance(before, dict) else ()
    return HeldStoreSettlement(ref.agent_id, len(waiting), removed, False)


def _merged_store_claim_ids(
    new_store: Mapping[str, Any] | None, old_store: Mapping[str, Any] | None
) -> list[str]:
    merged_claim_ids: list[str] = []
    for candidate_store in (new_store, old_store):
        raw_claims = (
            candidate_store.get("deliveryClaimIds")
            if isinstance(candidate_store, Mapping)
            else None
        )
        if isinstance(raw_claims, list):
            for cid in raw_claims:
                if isinstance(cid, str) and cid not in merged_claim_ids:
                    merged_claim_ids.append(cid)
    return merged_claim_ids


def settle_pending_migration_locked(
    ref: HeldSeatRef,
    receipt: dict[str, Any],
    updates: Mapping[str, Any],
    remove_fields: tuple[str, ...] = (),
) -> HeldStoreSettlement:
    """Settle a closing seat with an open migration in memory without creating ``<new_id>.json``."""
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    intent = parse_migration_intent(receipt)
    assert intent is not None, "pending migration expected"
    if intent.phase == "pending-closure-unlink":
        return _finish_pending_closure_unlink_locked(ref, receipt, intent, updates, remove_fields)
    old_ref, new_ref, old_store, new_store, merged, pending_lines = _validate_migration_stores(
        ref, receipt, intent
    )
    closures = dict(receipt.get(CLOSURES, {}))
    generation = str(ref.generation)
    before = closures.get(generation, {})
    _merge_pending_lines(receipt, pending_lines)
    merged_claim_ids = _merged_store_claim_ids(new_store, old_store)
    synthetic_store: dict[str, Any] | None = (
        {
            "messages": merged,
            **({"deliveryClaimIds": merged_claim_ids} if merged_claim_ids else {}),
        }
        if (old_store is not None or new_store is not None)
        else None
    )
    waiting = _closed_messages(receipt, synthetic_store, merged, before)
    closures[generation] = {
        "closedAt": before.get("closedAt") or _now_iso(),
        "waitingMessages": waiting,
    }
    receipt.update(
        {
            key: value
            for key, value in updates.items()
            if key not in (CLOSURES, "heldStoreGeneration", "heldWaiting", "heldMessageLines")
        }
    )
    for field in remove_fields:
        receipt.pop(field, None)
    receipt[MIGRATION] = {**receipt[MIGRATION], "phase": "pending-closure-unlink"}
    receipt.update({CLOSURES: closures, "heldWaiting": 0})
    # Persist durable closure + pending-closure-unlink BEFORE unlinking either store.
    _write_receipt(ref.receipt_path, receipt, archive_update="leafArchive" in updates)
    removed = False
    if new_store is not None and new_ref.store_path is not None:
        new_ref.store_path.unlink(missing_ok=True)
        removed = True
    if old_store is not None and old_ref.store_path is not None:
        old_ref.store_path.unlink(missing_ok=True)
        removed = True
    receipt.pop(MIGRATION, None)
    _write_receipt(ref.receipt_path, receipt, archive_update="leafArchive" in updates)
    return HeldStoreSettlement(ref.agent_id, len(waiting), removed, False)


def preview_effective_store(
    ref: HeldSeatRef, receipt: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Read effective waiting messages for settlement/reconciliation preview without mutating disk."""
    intent = parse_migration_intent(receipt)
    if intent is None:
        store = _settlement_store(ref, ref.store_path)
        return store, list(store["messages"]) if store is not None else []
    if intent.phase == "pending-closure-unlink":
        old_ref = HeldSeatRef(
            ref.receipt_path, ref.request_id, intent.source_id, ref.workspace, intent.generation
        )
        new_ref = HeldSeatRef(
            ref.receipt_path, ref.request_id, intent.target_id, ref.workspace, intent.generation
        )
        _validate_store_parent(old_ref)
        _validate_store_parent(new_ref)
        _regular_file(old_ref.store_path)
        _regular_file(new_ref.store_path)
        return None, []
    _old_ref, _new_ref, old_store, new_store, merged, _pending = _validate_migration_stores(
        ref, receipt, intent
    )
    return new_store or old_store, merged


def preview_held_store_migration(ref: HeldSeatRef) -> tuple[str, int] | None:
    """Non-mutating migration validation: returns ``(source_id, waiting_count)`` for cross-ID intents."""
    receipt = _current(ref)
    intent = parse_migration_intent(receipt)
    if intent is None:
        return None
    if intent.phase == "pending-closure-unlink":
        old_ref = HeldSeatRef(
            ref.receipt_path, ref.request_id, intent.source_id, ref.workspace, intent.generation
        )
        new_ref = HeldSeatRef(
            ref.receipt_path, ref.request_id, intent.target_id, ref.workspace, intent.generation
        )
        _validate_store_parent(old_ref)
        _validate_store_parent(new_ref)
        _regular_file(old_ref.store_path)
        _regular_file(new_ref.store_path)
        if intent.source_id == intent.target_id:
            return None
        closures = receipt.get(CLOSURES, {})
        before = closures.get(str(ref.generation), {}) if isinstance(closures, dict) else {}
        waiting = before.get("waitingMessages", ()) if isinstance(before, dict) else ()
        return intent.source_id, len(waiting)
    _old_ref, _new_ref, _old_store, _new_store, merged, _pending = _validate_migration_stores(
        ref, receipt, intent
    )
    if intent.source_id == intent.target_id:
        return None
    return intent.source_id, len(merged)


def _live_migration_intent(path: Path) -> MigrationIntent | None:
    from agents_remember.cli.role_launch_receipts import _read_receipt  # noqa: PLC0415

    receipt = _read_receipt(path)
    if receipt is None or receipt_is_closed(receipt):
        return None
    return parse_migration_intent(receipt)


def _ready_reset_rekey_intent(ref: HeldSeatRef) -> MigrationIntent | None:
    intent = _live_migration_intent(ref.receipt_path)
    if intent is not None and intent.phase in _FILE_WORK_PHASES:
        with exclusive_file_lock(ref.receipt_path, "role execution receipt"):
            current = _current(ref)
            if not receipt_is_closed(current) and has_pending_file_work(current):
                finish_migration_copy_locked(ref.receipt_path, current)
        intent = _live_migration_intent(ref.receipt_path)
    return intent if intent is not None and intent.phase == "pending-reset-rekey" else None


def complete_migration_reset_rekey(config: McpRuntimeConfig, ref: HeldSeatRef) -> bool:
    """Re-key migrated provider-limited rows onto ``new_id`` outside the receipt lock."""
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    intent = _ready_reset_rekey_intent(ref)
    if intent is None or ref.workspace is None:
        return False
    rows, complete = read_waiting_rows(ref.workspace, intent.target_id)
    if not complete:
        return False
    resets = [
        datetime.fromisoformat(row["limitedUntil"])
        for row in rows
        if isinstance(row.get("limitedUntil"), str) and row["limitedUntil"]
    ]
    index = HeldResetIndex(config.coordination_root)
    if resets:
        index.schedule(ResetTarget(intent.target_id, ref.receipt_path, ref.workspace, min(resets)))
    index.remove(intent.source_id)
    with exclusive_file_lock(ref.receipt_path, "role execution receipt"):
        current = _current(ref)
        live_intent = parse_migration_intent(current)
        if (
            live_intent is not None
            and live_intent.source_id == intent.source_id
            and live_intent.target_id == intent.target_id
            and live_intent.phase == "pending-reset-rekey"
        ):
            current.pop(MIGRATION, None)
            _write_receipt(ref.receipt_path, current)
    return True


def recover_held_store_migration(
    ref: HeldSeatRef, *, config: McpRuntimeConfig | None = None
) -> MigrationPostWork:
    """Recover any open store migration on ``ref``; route closed/closing receipts to settlement."""
    from agents_remember.cli.role_launch_receipts import _leaf_is_closing  # noqa: PLC0415

    waiting = 0
    reset_rekey = False
    should_settle = False
    with exclusive_file_lock(ref.receipt_path, "role execution receipt"):
        receipt = _current(ref)
        intent = parse_migration_intent(receipt)
        if intent is not None:
            if (
                intent.phase == "pending-closure-unlink"
                or receipt_is_closed(receipt)
                or _leaf_is_closing(receipt)
            ):
                should_settle = True
            elif intent.phase in _FILE_WORK_PHASES:
                waiting, reset_rekey = finish_migration_copy_locked(ref.receipt_path, receipt)
            elif intent.phase == "pending-reset-rekey":
                waiting = int(receipt.get("heldWaiting") or 0)
                reset_rekey = True
    if should_settle:
        settle_held_store(ref)
        return MigrationPostWork(ref, 0, False)
    post = MigrationPostWork(ref, waiting, reset_rekey)
    if config is not None:
        finish_migration_post_work(config, post)
    return post


def finish_migration_post_work(config: McpRuntimeConfig, post: MigrationPostWork) -> None:
    """Run unlocked queue/reset-index follow-up without failing an already-opened seat."""
    if post.held_waiting > 0:
        try:
            note_held_receipt(config, post.ref.receipt_path)
        except (OSError, ValueError, AuthorityError, HTTPException) as error:
            logger.warning(
                "Could not note migrated held receipt %s in queue: %s.",
                post.ref.receipt_path,
                error,
            )
    if post.reset_rekey_pending:
        try:
            complete_migration_reset_rekey(config, post.ref)
        except (OSError, sqlite3.Error, ValueError, AuthorityError, HTTPException) as error:
            logger.warning(
                "Could not complete migration reset-index re-key for %s; leaving recoverable: %s.",
                post.ref.agent_id,
                error,
            )


def reconcile_migration_source(
    ref: HeldSeatRef,
    source_agent_id: str,
    *,
    config: McpRuntimeConfig | None = None,
    remove_lock: bool = False,
) -> HeldStoreSettlement:
    """Recover a crashed migration's old store for opt-in shared reconciliation without closing ``ref``."""
    from agents_remember.cli.role_launch_receipts import _leaf_is_closing  # noqa: PLC0415

    waiting = 0
    reset_rekey = False
    had_store = False
    had_lock = False
    with exclusive_file_lock(ref.receipt_path, "role execution receipt"):
        receipt = _current(ref)
        intent = parse_migration_intent(receipt)
        if intent is None or intent.source_id != source_agent_id:
            raise AuthorityError(
                f"Receipt at {ref.receipt_path} does not name migration from {source_agent_id}."
            )
        old_ref = HeldSeatRef(
            ref.receipt_path, ref.request_id, source_agent_id, ref.workspace, intent.generation
        )
        _validate_store_parent(old_ref)
        had_store = _regular_file(old_ref.store_path)
        lock = _store_lock(old_ref)
        had_lock = _regular_file(lock)
        if (
            intent.phase == "pending-closure-unlink"
            or receipt_is_closed(receipt)
            or _leaf_is_closing(receipt)
        ):
            settled = settle_pending_migration_locked(ref, receipt, {})
            waiting = settled.message_count
            reset_rekey = False
        else:
            waiting, reset_rekey = finish_migration_copy_locked(ref.receipt_path, receipt)
        if remove_lock and had_lock and lock is not None:
            lock.unlink(missing_ok=True)
    if config is not None:
        finish_migration_post_work(config, MigrationPostWork(ref, waiting, reset_rekey))
    return HeldStoreSettlement(source_agent_id, waiting, had_store, remove_lock and had_lock)


def _resolved_opening_agent_id(outcome: LaunchOutcome, fallback: str) -> str:
    effective = outcome.effective_launch_call
    if isinstance(effective, dict):
        agent = effective.get("agent")
        if isinstance(agent, dict) and isinstance(agent.get("agentId"), str) and agent["agentId"]:
            return agent["agentId"]
    if isinstance(outcome.execution, dict):
        agent_id = outcome.execution.get("agentId")
        if isinstance(agent_id, str) and agent_id:
            return agent_id
    return fallback


def _preserve_unarchived_retry_debt(
    current: dict[str, Any], new_id: str, outcome: LaunchOutcome
) -> None:
    prior_retry = current.get(PENDING_RETRY_AGENT_ID)
    if not isinstance(prior_retry, str) or not prior_retry or prior_retry == new_id:
        return
    confirmation = outcome.binding_confirmation or current.get("bindingConfirmation")
    archived = confirmation.get("archivedAgentIds", []) if isinstance(confirmation, dict) else []
    if prior_retry not in archived and not current.get("pendingArchiveAgentId"):
        current["pendingArchiveAgentId"] = prior_retry


def _record_claim_mismatch_debt(ref: HeldSeatRef, current: dict[str, Any], new_id: str) -> None:
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    if new_id != ref.agent_id:
        current[PENDING_RETRY_AGENT_ID] = new_id
        current[PENDING_RETRY] = {"agentId": new_id, "generation": ref.generation}
    else:
        current["heldOpenPending"] = True
    current["detail"] = (
        f"Host agent {new_id} was created, but the held-message delivery claim changed before commit."
    )
    _write_receipt(ref.receipt_path, current)


def commit_held_seat_opening(  # noqa: PLR0913 -- carries optional atomic retry archive debt
    ref: HeldSeatRef,
    *,
    claim: str | None,
    delivered_ids: set[str],
    outcome: LaunchOutcome,
    allow_absent_claim: bool = False,
    pending_archive_agent_id: str | None = None,
) -> tuple[dict[str, Any], MigrationPostWork]:
    """Commit a held-seat opening atomically under one receipt lock (receipt-first for both paths)."""
    from agents_remember.cli.role_launch_confirmation import (  # noqa: PLC0415
        apply_held_open_confirmation,
        held_open_outcome_extras,
    )
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    extras = held_open_outcome_extras(outcome)
    new_id = _resolved_opening_agent_id(outcome, ref.agent_id)
    new_ref = HeldSeatRef(ref.receipt_path, ref.request_id, new_id, ref.workspace, ref.generation)
    with open_held_store(ref) as transaction:
        current = transaction.receipt
        _validate_store_parent(ref)
        _validate_store_parent(new_ref)
        old_path = _batch_store(ref)
        _regular_file(new_ref.store_path)
        old_store = _settlement_store(ref, old_path) or _blank_store(ref.agent_id)
        if not allow_absent_claim and old_store.get("deliveryClaim") != claim:
            _record_claim_mismatch_debt(ref, current, new_id)
            raise AuthorityError("The held-message delivery claim changed before opening commit.")
        removed = [row for row in old_store["messages"] if row.get("id") in delivered_ids]
        survivors = [
            _migrated_row(row, target_reason="recipient-in-turn")
            for row in old_store["messages"]
            if row.get("id") not in delivered_ids
        ]
        _preserve_unarchived_retry_debt(current, new_id, outcome)
        if pending_archive_agent_id and not current.get("pendingArchiveAgentId"):
            current["pendingArchiveAgentId"] = pending_archive_agent_id
        _merge_pending_lines(current, list(old_store.get("pendingLines", ())))
        record_lines(current, removed, "delivered")
        current.update(
            status="running",
            detail="The held seat opened with its handover and its waiting messages in one turn.",
            openedHeldAt=_now_iso(),
            hostAgentExists=True,
        )
        if isinstance(outcome.execution, dict):
            current["execution"] = outcome.execution
        if isinstance(outcome.applied, dict):
            current["agent"] = outcome.applied
        apply_held_open_confirmation(current, {"outcome": "opened", **extras})
        current["agentId"] = new_id
        current.pop("heldOpenPending", None)
        current.pop(PENDING_RETRY_AGENT_ID, None)
        current.pop(PENDING_RETRY, None)
        current["heldWaiting"] = len(survivors)
        reset_rekey = new_id != ref.agent_id and _row_has_limited_until(survivors)
        current[MIGRATION] = {
            "from": ref.agent_id,
            "to": new_id,
            "generation": ref.generation,
            "claim": old_store.get("deliveryClaim"),
            "survivorIds": [str(row["id"]) for row in survivors],
            "deliveredIds": [str(row["id"]) for row in removed],
            "resetRekeyPending": reset_rekey,
            "phase": "pending-copy",
        }
        # Receipt-first for BOTH same-ID prune and retried migration.
        _write_receipt(ref.receipt_path, current)
        held_waiting, reset_rekey = finish_migration_copy_locked(ref.receipt_path, current)
    result: dict[str, Any] = {
        "outcome": "opened",
        "detail": "The held seat opened with its handover and its waiting messages in one turn.",
        "appliedToReceipt": True,
        "liveAgentId": new_id,
        "heldWaiting": held_waiting,
        "migratedIds": [str(row["id"]) for row in survivors],
        "ended": removed,
        "endedIds": [str(row["id"]) for row in removed],
        "how": "delivered",
        "execution": outcome.execution,
        "applied": outcome.applied,
        **extras,
    }
    return result, MigrationPostWork(new_ref, held_waiting, reset_rekey)


def commit_retried_launch_migration(
    old_ref: HeldSeatRef, receipt: dict[str, Any]
) -> MigrationPostWork:
    """Commit a retried ordinary launch's receipt and migrate ``start-unfinished`` rows under lock."""
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    new_ref = held_seat_ref(old_ref.receipt_path, receipt)
    receipt.pop(PENDING_RETRY_AGENT_ID, None)
    receipt.pop(PENDING_RETRY, None)
    if new_ref.agent_id == old_ref.agent_id or old_ref.workspace is None:
        _write_receipt(old_ref.receipt_path, receipt)
        waiting = (
            waiting_total(new_ref.workspace, new_ref.agent_id)
            if new_ref.workspace is not None
            else 0
        )
        return MigrationPostWork(new_ref, waiting, False)
    _validate_store_parent(old_ref)
    _validate_store_parent(new_ref)
    _regular_file(new_ref.store_path)
    old_store = _settlement_store(old_ref, old_ref.store_path)
    if old_store is None:
        waiting = (
            waiting_total(new_ref.workspace, new_ref.agent_id)
            if new_ref.workspace is not None
            else 0
        )
        receipt["heldWaiting"] = waiting
        _write_receipt(old_ref.receipt_path, receipt)
        return MigrationPostWork(new_ref, waiting, False)
    target_reason = _migration_target_reason(receipt)
    survivors = [_migrated_row(row, target_reason=target_reason) for row in old_store["messages"]]
    _merge_pending_lines(receipt, list(old_store.get("pendingLines", ())))
    reset_rekey = _row_has_limited_until(survivors)
    receipt["heldWaiting"] = len(survivors)
    receipt[MIGRATION] = {
        "from": old_ref.agent_id,
        "to": new_ref.agent_id,
        "generation": old_ref.generation,
        "claim": None,
        "survivorIds": [str(row["id"]) for row in survivors],
        "deliveredIds": [],
        "resetRekeyPending": reset_rekey,
        "phase": "pending-copy",
    }
    _write_receipt(old_ref.receipt_path, receipt)
    held_waiting, reset_rekey = finish_migration_copy_locked(old_ref.receipt_path, receipt)
    return MigrationPostWork(new_ref, held_waiting, reset_rekey)
