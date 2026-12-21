"""Unresolved held-open reconciliation and drain preparation helpers.

Extracted from ``role_held_migration`` and ``role_held_messages`` so unresolved-open
reconciliation, drain preflight identity checks, and retry-follow drain logic live in one
cohesive module while keeping ``role_held_messages`` and ``role_held_migration`` comfortably
under the file-size budget.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.cli.paseo_launch import (
    adopted_execution,
    opening_first_message_id,
)
from agents_remember.cli.role_held_migration import (
    commit_held_seat_opening,
    finish_migration_post_work,
    has_pending_migration,
    is_same_request_binding_retry_moved,
    recover_held_store_migration,
)
from agents_remember.cli.role_held_store import (
    PENDING_RETRY,
    PENDING_RETRY_AGENT_ID,
    HeldSeatClosed,
    HeldSeatRef,
    _batch_store,
    _current,
    _merge_pending_lines,
    _settle,
    _settlement_store,
    held_seat_ref,
    open_held_store,
    receipt_is_closed,
    settle_held_store,
)
from agents_remember.controlplane.held_store_layout import (
    _now_iso,
    _read_store_file,
    _write_store_file,
    combined_message_id,
    live_claim,
)
from agents_remember.errors import HostCallFailure
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import AgentReading, host_port
from agents_remember.models.role_launch import LaunchOutcome

_END_NOT_DELIVERED = "not-delivered-archived-or-gone"


@dataclass(frozen=True, slots=True)
class _UnresolvedOpenState:
    stored_claim: str | None
    claim_ids: set[str]
    retry_id: str | None
    pending_archive_id: str | None
    applied: dict[str, Any] | None
    execution: dict[str, Any] | None
    replay_request: dict[str, Any] | None
    base_idempotency_key: str | None


def closed_drain(error: HeldSeatClosed) -> dict[str, Any]:
    outcome = {
        "generation-changed": "recipient-generation-closed",
        "workspace-missing": "nothing-waiting",
    }.get(error.reason, "recipient-archived")
    return {"outcome": outcome, "agentId": error.agent_id, "detail": str(error)}


def _stale_claim_seconds() -> float:
    from agents_remember.cli import role_held_messages  # noqa: PLC0415

    return role_held_messages.STALE_CLAIM_SECONDS


def claim_batch(ref: HeldSeatRef) -> tuple[list[dict[str, Any]], str] | None:
    """Claim everything waiting for one delivery; a live claim is never taken over.

    A stale claim resumes exactly its batch, with its stable id: the earlier drain
    may have sent it before the crash, so the host's message-id deduplication
    settles the resend. Later arrivals stay ordered behind it for the next batch.
    """
    path = _batch_store(ref)
    with open_held_store(ref):
        store = _read_store_file(path, ref.agent_id)
        messages = [row for row in store["messages"] if isinstance(row, dict)]
        if not messages or live_claim(store, _stale_claim_seconds()) is not None:
            return None
        if isinstance(store.get("deliveryClaim"), str):
            member_ids = [
                entry for entry in store.get("deliveryClaimIds", []) if isinstance(entry, str)
            ]
            if member_ids:
                by_id = {row.get("id"): row for row in messages if isinstance(row.get("id"), str)}
                resumed = [by_id[entry] for entry in member_ids if entry in by_id]
                if resumed:
                    claim = str(store["deliveryClaim"])
                    store["deliveryClaimAt"] = _now_iso()
                    _write_store_file(path, store)
                    return resumed, claim
        claim = combined_message_id(messages)
        store["deliveryClaim"] = claim
        store["deliveryClaimAt"] = _now_iso()
        store["deliveryClaimIds"] = [row.get("id") for row in messages]
        _write_store_file(path, store)
    return messages, claim


def flush_pending_lines(ref: HeldSeatRef) -> bool:
    """Publish staged receipt lines before removing them from the store."""
    from agents_remember.cli.pipeline.seat_store import (  # noqa: PLC0415
        PipelineSeatStore,
        SeatIdentityGuard,
        is_guided_pipeline_receipt,
    )
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    path = _batch_store(ref)
    try:
        with open_held_store(ref) as transaction:
            store = _read_store_file(path, ref.agent_id)
            staged = [row for row in store.get("pendingLines", ()) if isinstance(row, dict)]
            if not staged:
                return True
            if is_guided_pipeline_receipt(transaction.receipt):
                guard = SeatIdentityGuard.from_receipt(
                    transaction.receipt,
                    allow_closing=True,
                    allow_retired=True,
                    allow_retire_intent=True,
                )

                def _merge(live: dict[str, Any]) -> dict[str, Any]:
                    _merge_pending_lines(live, staged)
                    return live

                tx = PipelineSeatStore.transition(
                    ref.receipt_path, guard, _merge, touch_updated_at=False
                )
                if not tx.committed:
                    return False
                if tx.receipt is not None:
                    transaction.receipt.clear()
                    transaction.receipt.update(tx.receipt)
            else:
                _merge_pending_lines(transaction.receipt, staged)
                _write_receipt(ref.receipt_path, transaction.receipt)
            store["pendingLines"] = []
            _write_store_file(path, store)
    except HeldSeatClosed:
        raise
    except (ValueError, OSError):
        return False
    return True


def drain_moved_retry(
    config: McpRuntimeConfig,
    receipt_path: Path,
    receipt: dict[str, Any],
    error: HeldSeatClosed,
) -> dict[str, Any]:
    """Follow a verified same-request, same-generation, same-workspace retry move once."""
    from agents_remember.cli.role_held_messages import (  # noqa: PLC0415
        apply_drain_to_receipt,
        drain_held,
    )
    from agents_remember.cli.role_launch_receipts import _read_receipt  # noqa: PLC0415

    fresh = _read_receipt(receipt_path)
    if not is_same_request_binding_retry_moved(receipt, fresh):
        return closed_drain(error)
    assert fresh is not None
    try:
        recover_held_store_migration(held_seat_ref(receipt_path, fresh), config=config)
    except HeldSeatClosed as moved_error:
        return closed_drain(moved_error)
    fresh = _read_receipt(receipt_path)
    if not is_same_request_binding_retry_moved(receipt, fresh):
        return closed_drain(error)
    assert fresh is not None
    retried = drain_held(config, receipt_path, fresh, _followed_retry=True)
    live_id = str(retried.get("liveAgentId") or fresh["agentId"])
    if retried.get("outcome") in {
        "delivered",
        "opened",
        "recipient-gone",
        "seat-lost",
        "partially-delivered",
    } and not retried.get("appliedToReceipt"):
        retried["appliedToReceipt"] = apply_drain_to_receipt(
            receipt_path, retried, expected=held_seat_ref(receipt_path, fresh)
        )
    return {**retried, "liveAgentId": live_id}


def expire_held_open_claim(ref: HeldSeatRef, claim: str) -> None:
    """Expire ``deliveryClaimAt`` on ``no-answer`` while preserving claim + ids for reconciliation."""
    with open_held_store(ref):
        store_path = ref.store_path
        if store_path is None or not store_path.exists():
            return
        store = _settlement_store(ref, store_path)
        if store is None or store.get("deliveryClaim") != claim:
            return
        store.pop("deliveryClaimAt", None)
        _write_store_file(store_path, store)


def _probe_unresolved_candidates(
    config: McpRuntimeConfig, candidates: list[str]
) -> tuple[dict[str, AgentReading], str | None]:
    readings: dict[str, AgentReading] = {}
    for candidate in candidates:
        if candidate in readings:
            continue
        reading = host_port().read_seat(config, candidate)
        if not reading.reachable:
            return {}, str(reading.unreachable_reason or "The host could not be reached.")
        readings[candidate] = reading
    return readings, None


def _host_proves_opening_delivered(
    config: McpRuntimeConfig,
    ref: HeldSeatRef,
    agent_id: str,
    base_idempotency_key: str | None,
) -> tuple[bool, str | None]:
    """Prove the host recorded Paseo's exact ``<effective_idempotencyKey>:first-message`` prompt."""
    first_message_id = opening_first_message_id(
        ref.request_id, ref.agent_id, agent_id, base_idempotency_key=base_idempotency_key
    )
    try:
        return host_port().seat_has_message(config, agent_id, first_message_id), None
    except HostCallFailure as error:
        return False, str(error)


def _archive_unresolved_id(config: McpRuntimeConfig, agent_id: str) -> bool:
    try:
        reply = host_port().archive_seat(config, agent_id)
    except HostCallFailure:
        return False
    return reply.found is False or reply.archived is True


def _clear_unresolved_open_fence(
    ref: HeldSeatRef,
    *,
    expected_retry_id: str | None,
    expected_claim: str | None,
    clear_pending_archive: bool = False,
) -> bool:
    """Clear the unresolved-open fence only if retry ID and claim still match under the receipt lock."""
    from agents_remember.cli.pipeline.seat_store import (  # noqa: PLC0415
        PipelineSeatStore,
        SeatIdentityGuard,
        is_guided_pipeline_receipt,
    )
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    with open_held_store(ref) as transaction:
        current = transaction.receipt
        if current.get("status") != "held":
            return False
        live_retry = current.get(PENDING_RETRY_AGENT_ID)
        current_retry = live_retry if isinstance(live_retry, str) and live_retry else None
        if current_retry != expected_retry_id:
            return False
        store_path = ref.store_path
        store = (
            _settlement_store(ref, store_path)
            if store_path is not None and store_path.exists()
            else None
        )
        live_claim_value = store.get("deliveryClaim") if store is not None else None
        current_claim = (
            live_claim_value if isinstance(live_claim_value, str) and live_claim_value else None
        )
        if current_claim != expected_claim:
            return False
        if is_guided_pipeline_receipt(current):
            guard = SeatIdentityGuard.from_receipt(
                current,
                expected_statuses=("held",),
                allow_closing=True,
                allow_retired=True,
                allow_retire_intent=True,
            )

            def _clear_fence(live: dict[str, Any]) -> dict[str, Any]:
                live.pop("heldOpenPending", None)
                live.pop(PENDING_RETRY_AGENT_ID, None)
                live.pop(PENDING_RETRY, None)
                if clear_pending_archive:
                    live.pop("pendingArchiveAgentId", None)
                return live

            tx = PipelineSeatStore.transition(
                ref.receipt_path, guard, _clear_fence, touch_updated_at=False
            )
            if not tx.committed:
                return False
        else:
            current.pop("heldOpenPending", None)
            current.pop(PENDING_RETRY_AGENT_ID, None)
            current.pop(PENDING_RETRY, None)
            if clear_pending_archive:
                current.pop("pendingArchiveAgentId", None)
            _write_receipt(ref.receipt_path, current)
        if store is not None and store_path is not None and store.get("deliveryClaim") is not None:
            store.pop("deliveryClaim", None)
            store.pop("deliveryClaimAt", None)
            store.pop("deliveryClaimIds", None)
            _write_store_file(store_path, store)
    return True


def _settle_unopened_lost_seat(
    ref: HeldSeatRef,
    *,
    expected_retry_id: str | None,
    detail: str,
) -> dict[str, Any]:
    """Atomically settle a held seat whose unopened retry and original ID are archived on the host."""
    with exclusive_file_lock(ref.receipt_path, "role execution receipt"):
        current = _current(ref)
        live_retry = current.get(PENDING_RETRY_AGENT_ID)
        current_retry = live_retry if isinstance(live_retry, str) and live_retry else None
        if current.get("status") != "held" or current_retry != expected_retry_id:
            return {
                "outcome": "still-held",
                "detail": "The held seat state changed during reconciliation.",
            }
        _settle(
            ref,
            current,
            {"status": "rejected", "detail": detail},
            remove_fields=(
                "replayRequest",
                "heldOpeningPrompt",
                "heldOpenPending",
                PENDING_RETRY_AGENT_ID,
                PENDING_RETRY,
            ),
        )
        closure = (current.get("heldStoreClosures") or {}).get(str(ref.generation), {})
    waiting = list(closure.get("waitingMessages", ())) if isinstance(closure, dict) else []
    return {
        "outcome": "seat-lost",
        "appliedToReceipt": True,
        "detail": detail,
        "ended": waiting,
        "endedIds": [str(row["id"]) for row in waiting if isinstance(row, dict) and row.get("id")],
        "how": _END_NOT_DELIVERED,
    }


def _non_empty_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _dict_copy(value: Any) -> dict[str, Any] | None:
    return dict(value) if isinstance(value, dict) else None


def _build_unresolved_open_state(
    current: Mapping[str, Any], store: Mapping[str, Any] | None
) -> _UnresolvedOpenState:
    raw_claim_ids = store.get("deliveryClaimIds") if store is not None else None
    claim_ids = (
        {item for item in raw_claim_ids if isinstance(item, str)}
        if isinstance(raw_claim_ids, list)
        else set()
    )
    replay_request = _dict_copy(current.get("replayRequest"))
    agent_call = replay_request.get("agent") if replay_request is not None else None
    return _UnresolvedOpenState(
        stored_claim=_non_empty_str(store.get("deliveryClaim") if store is not None else None),
        claim_ids=claim_ids,
        retry_id=_non_empty_str(current.get(PENDING_RETRY_AGENT_ID)),
        pending_archive_id=_non_empty_str(current.get("pendingArchiveAgentId")),
        applied=current["agent"] if isinstance(current.get("agent"), dict) else None,
        execution=_dict_copy(current.get("execution")),
        replay_request=replay_request,
        base_idempotency_key=_non_empty_str(
            agent_call.get("idempotencyKey") if isinstance(agent_call, dict) else None
        ),
    )


def _read_unresolved_open_state(
    ref: HeldSeatRef,
) -> tuple[_UnresolvedOpenState | None, dict[str, Any] | None]:
    with open_held_store(ref) as transaction:
        current = transaction.receipt
        if current.get("status") != "held":
            return None, None
        store = _settlement_store(ref, ref.store_path)
        if store is not None and live_claim(store, _stale_claim_seconds()) is not None:
            return None, {
                "outcome": "still-held",
                "detail": "The held seat opening is already in progress.",
            }
        return _build_unresolved_open_state(current, store), None


def _adoption_confirmation(old_agent_id: str, adopted_id: str) -> dict[str, Any] | None:
    if adopted_id == old_agent_id:
        return None
    return {
        "status": "confirmed",
        "retried": True,
        "archivedAgentIds": [old_agent_id],
        "recoveredAfterCrash": True,
    }


def _adopt_live_unresolved_seat(
    config: McpRuntimeConfig,
    ref: HeldSeatRef,
    state: _UnresolvedOpenState,
    adopted: str,
    extras_to_archive: list[str],
) -> dict[str, Any]:
    from agents_remember.cli.role_activity import publish_receipt_role_agent  # noqa: PLC0415
    from agents_remember.cli.role_launch_confirmation import _retry_launch_call  # noqa: PLC0415
    from agents_remember.cli.role_launch_receipts import _read_receipt  # noqa: PLC0415

    execution, applied, exec_err = adopted_execution(
        config,
        adopted,
        prior_execution=state.execution,
        replay_request=state.replay_request,
        fallback_applied=state.applied,
    )
    if exec_err is not None or execution is None:
        return {
            "outcome": "host-unreachable",
            "detail": exec_err or f"Could not inspect adopted seat {adopted} on the host.",
        }
    unarchived_extras = [
        extra for extra in extras_to_archive if not _archive_unresolved_id(config, extra)
    ]
    effective_call = (
        _retry_launch_call(state.replay_request, adopted)
        if adopted != ref.agent_id and isinstance(state.replay_request, dict)
        else None
    )
    result, post_work = commit_held_seat_opening(
        ref,
        claim=state.stored_claim,
        delivered_ids=state.claim_ids,
        outcome=LaunchOutcome(
            kind="created",
            execution=execution,
            applied=applied,
            binding_confirmation=_adoption_confirmation(ref.agent_id, adopted),
            effective_launch_call=effective_call,
        ),
        allow_absent_claim=state.stored_claim is None,
        pending_archive_agent_id=unarchived_extras[0] if unarchived_extras else None,
    )
    finish_migration_post_work(config, post_work)
    fresh = _read_receipt(ref.receipt_path)
    if fresh is not None:
        publish_receipt_role_agent(config, fresh)
    return result


def _is_cleanly_unopened(reading: AgentReading) -> bool:
    """Strict three-way negative guard: only idle, inactive, ``last_turn == 'none'``, no flags."""
    return (
        reading.lifecycle == "idle"
        and not reading.turn_active
        and reading.last_turn == "none"
        and reading.pending_permission is None
        and reading.error is None
        and reading.attention is None
    )


def _reconcile_live_unresolved_seat(
    config: McpRuntimeConfig,
    ref: HeldSeatRef,
    state: _UnresolvedOpenState,
    readings: dict[str, AgentReading],
    live_ids: list[str],
) -> dict[str, Any] | None:
    proven_ids: list[str] = []
    for candidate in live_ids:
        proven, probe_err = _host_proves_opening_delivered(
            config, ref, candidate, state.base_idempotency_key
        )
        if probe_err is not None:
            return {"outcome": "host-unreachable", "detail": probe_err}
        if proven:
            proven_ids.append(candidate)
    if proven_ids:
        adopted = proven_ids[0]
        extras = [cid for cid in live_ids if cid != adopted]
        return _adopt_live_unresolved_seat(config, ref, state, adopted, extras)
    for candidate in live_ids:
        if not _is_cleanly_unopened(readings[candidate]):
            return {
                "outcome": "still-held",
                "detail": (
                    f"Seat {candidate} has no host record of the opening prompt and is not "
                    "cleanly unopened; preserving waiting messages and retry ownership."
                ),
            }
    # Every live candidate is cleanly unopened idle with no prompt: archive safely, keep M1.
    for live_id in live_ids:
        if not _archive_unresolved_id(config, live_id):
            return {
                "outcome": "host-unreachable",
                "detail": f"Unopened seat {live_id} could not be archived safely; waiting messages preserved.",
            }
    old_reading = readings.get(ref.agent_id)
    old_archived = ref.agent_id in live_ids or (
        old_reading is not None and (old_reading.archived or old_reading.found)
    )
    if old_archived:
        return _settle_unopened_lost_seat(
            ref,
            expected_retry_id=state.retry_id,
            detail="The unopened held seat was archived during recovery before its prompt ran.",
        )
    cleared = _clear_unresolved_open_fence(
        ref, expected_retry_id=state.retry_id, expected_claim=state.stored_claim
    )
    return (
        None
        if cleared
        else {"outcome": "still-held", "detail": "The held seat state changed during recovery."}
    )


def _reconcile_absent_unresolved_seat(
    config: McpRuntimeConfig,
    ref: HeldSeatRef,
    state: _UnresolvedOpenState,
    readings: dict[str, AgentReading],
) -> dict[str, Any] | None:
    if state.retry_id is not None and not readings[state.retry_id].archived:
        # B is merely absent (possibly still creating); never drop pendingRetryAgentId ownership.
        return {
            "outcome": "still-held",
            "detail": f"Pending retry seat {state.retry_id} is not confirmed live or archived yet; preserving ownership.",
        }
    old_reading = readings.get(ref.agent_id)
    if (old_reading is not None and old_reading.archived) or (
        state.retry_id is not None and readings[state.retry_id].archived
    ):
        return _settle_unopened_lost_seat(
            ref,
            expected_retry_id=state.retry_id,
            detail="The held seat and any retry attempt are already archived on the host; waiting messages ended as not delivered.",
        )
    if state.pending_archive_id is not None and not _archive_unresolved_id(
        config, state.pending_archive_id
    ):
        return {
            "outcome": "host-unreachable",
            "detail": f"Could not archive predecessor agent {state.pending_archive_id} before reopening.",
        }
    cleared = _clear_unresolved_open_fence(
        ref,
        expected_retry_id=state.retry_id,
        expected_claim=state.stored_claim,
        clear_pending_archive=state.pending_archive_id is not None,
    )
    return (
        None
        if cleared
        else {"outcome": "still-held", "detail": "The held seat state changed during recovery."}
    )


def reconcile_unresolved_held_open(
    config: McpRuntimeConfig, ref: HeldSeatRef, receipt: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Reconcile an entered held-seat open (``heldOpenPending`` / ``pendingRetryAgentId``) before reopening."""
    from agents_remember.cli.pipeline.seat_store import (  # noqa: PLC0415
        is_guided_pipeline_receipt,
    )

    if is_guided_pipeline_receipt(receipt):
        return None
    if receipt.get("status") != "held" or (
        receipt.get("heldOpenPending") is not True
        and not isinstance(receipt.get(PENDING_RETRY_AGENT_ID), str)
    ):
        return None
    state, early = _read_unresolved_open_state(ref)
    if early is not None or state is None:
        return early
    candidates = [cid for cid in (state.retry_id, ref.agent_id) if cid]
    readings, unreachable = _probe_unresolved_candidates(config, candidates)
    if unreachable is not None:
        return {"outcome": "host-unreachable", "detail": unreachable}
    live_ids = [
        cid
        for cid in candidates
        if cid in readings and readings[cid].found and not readings[cid].archived
    ]
    if live_ids:
        return _reconcile_live_unresolved_seat(config, ref, state, readings, live_ids)
    return _reconcile_absent_unresolved_seat(config, ref, state, readings)


def _revalidated_ref(
    ref: HeldSeatRef, fresh: dict[str, Any] | None
) -> tuple[HeldSeatRef, dict[str, Any]]:
    if fresh is None or receipt_is_closed(fresh):
        raise HeldSeatClosed(ref.agent_id, "closed")
    fresh_ref = held_seat_ref(ref.receipt_path, fresh)
    if fresh_ref.request_id != ref.request_id or fresh_ref.agent_id != ref.agent_id:
        raise HeldSeatClosed(ref.agent_id, "receipt-moved")
    if fresh_ref.generation != ref.generation:
        raise HeldSeatClosed(ref.agent_id, "generation-changed")
    if fresh_ref.workspace != ref.workspace:
        raise HeldSeatClosed(ref.agent_id, "workspace-missing")
    return fresh_ref, fresh


def prepare_drain_seat(
    config: McpRuntimeConfig, receipt_path: Path, receipt: dict[str, Any]
) -> tuple[HeldSeatRef, dict[str, Any] | None]:
    """Recover pending migration and reconcile unresolved held opens while preserving seat identity."""
    from agents_remember.cli.role_launch_receipts import _read_receipt  # noqa: PLC0415

    ref = held_seat_ref(receipt_path, receipt)
    if has_pending_migration(receipt):
        recover_held_store_migration(ref, config=config)
        ref, receipt = _revalidated_ref(ref, _read_receipt(receipt_path))
    reconciled = reconcile_unresolved_held_open(config, ref, receipt)
    if reconciled is not None:
        return ref, reconciled
    if receipt.get("heldOpenPending") is True or receipt.get(PENDING_RETRY_AGENT_ID):
        ref, receipt = _revalidated_ref(ref, _read_receipt(receipt_path))
    return ref, None


def _keep_pending_retry_unknown(path: Path, current: dict[str, Any], detail: str) -> Any:
    from fastapi.responses import JSONResponse  # noqa: PLC0415

    from agents_remember.cli import role_launch_receipts as receipts  # noqa: PLC0415
    from agents_remember.cli.pipeline.seat_store import (  # noqa: PLC0415
        PipelineSeatStore,
        SeatIdentityGuard,
        is_guided_pipeline_receipt,
    )

    if is_guided_pipeline_receipt(current):
        guard = SeatIdentityGuard.from_receipt(
            current,
            allow_closing=True,
            allow_retired=True,
            allow_retire_intent=True,
        )

        def _keep_detail(live: dict[str, Any]) -> dict[str, Any]:
            live.update(detail=detail, updatedAt=receipts._now_iso())
            return live

        tx = PipelineSeatStore.transition(path, guard, _keep_detail, touch_updated_at=False)
        payload = receipts._public_execution(tx.receipt if tx.receipt is not None else current)
        return JSONResponse(payload, status_code=202)
    with exclusive_file_lock(path, "role execution receipt"):
        fresh = receipts._same_request_receipt(path, current)
        fresh.update(status="unknown", detail=detail, updatedAt=receipts._now_iso())
        receipts._write_receipt(path, fresh)
        payload = receipts._public_execution(fresh)
    return JSONResponse(payload, status_code=202)


def _publish_reconciled_ordinary_retry(
    config: McpRuntimeConfig,
    path: Path,
    current: dict[str, Any],
    launch_call: dict[str, Any],
    outcome: LaunchOutcome,
) -> Any:
    from agents_remember.cli.role_activity import publish_receipt_role_agent  # noqa: PLC0415
    from agents_remember.cli.role_held_store import MigrationPostWork  # noqa: PLC0415
    from agents_remember.cli.role_launch_outcome import publish_launch_outcome  # noqa: PLC0415
    from agents_remember.cli.role_launch_receipts import (  # noqa: PLC0415
        _leaf_is_closing,
        _predecessor_held_ref,
        _read_receipt,
        _refuse_closing_launch,
        _same_request_receipt,
    )
    from agents_remember.cli.role_retirement_receipt import (  # noqa: PLC0415
        finish_replacing_predecessor,
    )
    from agents_remember.cli.role_step_up_decisions import record_step_up  # noqa: PLC0415

    prior = _predecessor_held_ref(path, current, launch_call)
    post_work: list[MigrationPostWork] = []
    with exclusive_file_lock(path, "role execution receipt"):
        fresh = _same_request_receipt(path, current)
        settled = finish_replacing_predecessor(path, fresh, launch_call, outcome)
        if prior is not None and settled.predecessor_settled:
            settle_held_store(prior, host_state="archived")
        if _leaf_is_closing(fresh):
            closing_refusal = True
            response = None
        else:
            closing_refusal = False
            response = publish_launch_outcome(
                path, fresh, launch_call, settled, post_work=post_work
            )
            record_step_up(config, fresh)
    if closing_refusal:
        return _refuse_closing_launch(
            config, path, fresh, creation_returned=outcome.kind == "created"
        )
    for work in post_work:
        finish_migration_post_work(config, work)
    updated = _read_receipt(path)
    if updated is not None and outcome.kind == "created":
        publish_receipt_role_agent(config, updated)
    return response


def _pending_ordinary_retry_target(
    current: dict[str, Any], launch_call: dict[str, Any]
) -> tuple[str, dict[str, Any] | None] | None:
    from agents_remember.cli.pipeline.seat_store import (  # noqa: PLC0415
        is_guided_pipeline_receipt,
    )

    if is_guided_pipeline_receipt(current) or current.get("status") not in {"starting", "unknown"}:
        return None
    pending_b = current.get(PENDING_RETRY_AGENT_ID)
    agent_call = launch_call.get("agent")
    call_agent = agent_call if isinstance(agent_call, dict) else None
    call_agent_id = call_agent.get("agentId") if call_agent is not None else None
    if not isinstance(pending_b, str) or not pending_b or call_agent_id == pending_b:
        return None
    return pending_b, call_agent


def _ordinary_retry_adopted_outcome(
    config: McpRuntimeConfig,
    ref: HeldSeatRef,
    current: dict[str, Any],
    launch_call: dict[str, Any],
    pending_b: str,
) -> tuple[LaunchOutcome | None, str | None]:
    from agents_remember.cli.role_launch_confirmation import _retry_launch_call  # noqa: PLC0415

    execution, applied, exec_err = adopted_execution(
        config,
        pending_b,
        prior_execution=_dict_copy(current.get("execution")),
        replay_request=launch_call,
        fallback_applied=current["agent"] if isinstance(current.get("agent"), dict) else None,
    )
    if exec_err is not None or execution is None:
        return (
            None,
            exec_err or f"Pending retry seat {pending_b} could not be inspected on the host.",
        )
    return (
        LaunchOutcome(
            kind="created",
            execution=execution,
            applied=applied,
            binding_confirmation=_adoption_confirmation(ref.agent_id, pending_b),
            effective_launch_call=_retry_launch_call(launch_call, pending_b),
        ),
        None,
    )


def reconcile_pending_ordinary_retry(
    config: McpRuntimeConfig,
    path: Path,
    current: dict[str, Any],
    launch_call: dict[str, Any],
) -> Any:
    """Reconcile a crashed ordinary launch with ``pendingRetryAgentId=B`` before replaying stale ``A``."""
    from agents_remember.cli.role_launch_confirmation import (  # noqa: PLC0415
        BINDING_CONFIRMATION_FAILED_CODE,
    )

    target = _pending_ordinary_retry_target(current, launch_call)
    if target is None:
        return None
    pending_b, agent_call = target
    reading = host_port().read_seat(config, pending_b)
    if not reading.reachable or (not reading.found and not reading.archived):
        return _keep_pending_retry_unknown(
            path,
            current,
            f"Pending retry seat {pending_b} is not confirmed live or archived on the host yet; preserving retry ownership.",
        )
    if reading.archived:
        outcome = LaunchOutcome(
            kind="refused",
            code=BINDING_CONFIRMATION_FAILED_CODE,
            message=f"Pending retry seat {pending_b} was already archived on the host.",
            binding_confirmation={
                "status": "failed",
                "retried": True,
                "archivedAgentIds": [pending_b],
            },
        )
        return _publish_reconciled_ordinary_retry(config, path, current, launch_call, outcome)
    ref = held_seat_ref(path, current)
    if agent_call is not None and _non_empty_str(agent_call.get("prompt")):
        base_key = _non_empty_str(agent_call.get("idempotencyKey"))
        proven, probe_err = _host_proves_opening_delivered(config, ref, pending_b, base_key)
        if probe_err is not None or not proven:
            return _keep_pending_retry_unknown(
                path,
                current,
                f"Pending retry seat {pending_b} is live without confirmed opening delivery; preserving retry ownership.",
            )
    adopted_outcome, exec_err = _ordinary_retry_adopted_outcome(
        config, ref, current, launch_call, pending_b
    )
    if adopted_outcome is None:
        return _keep_pending_retry_unknown(path, current, exec_err or "")
    return _publish_reconciled_ordinary_retry(config, path, current, launch_call, adopted_outcome)
