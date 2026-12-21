"""Bounded CAS-safe active-pipeline recovery index and lifespan recovery tick.

Tracks live starting/running guided-pipeline receipts and unresolved terminal delivery
intents in ``<coordination_root>/temp/pipeline-recovery-index.json`` with atomic writes and
generation-tuple CAS checks so recovery ticks never clobber or forget a newer generation or
repair round.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from agents_remember.cli.pipeline.seat_store import (
    ObserverState,
    PipelineSeatStore,
    is_closing_receipt,
    is_guided_pipeline_receipt,
    nonblank_str,
    now_iso,
    parse_iso,
    pipeline_inner_seat_ids,
    pipeline_uncertain_seat_ids,
)
from agents_remember.cli.role_activity import unpublish_receipt_role_agent
from agents_remember.controlplane.held_store_discovery import ReceiptWalk, receipt_roots
from agents_remember.kernel.atomic_write import atomic_write_text
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig

RECOVERY_INDEX_SCHEMA = "ar-pipeline-recovery-index/v1"
MAX_RECOVERY_INDEX_ENTRIES = 256
MAX_RECOVERY_PER_TICK = 16
MAX_STARTUP_REBUILD_RECEIPTS = 512

type RecoveryGenerationKey = tuple[str, str, Any, int]


def _read_live_receipt_safe(receipt_path: Path) -> tuple[str, dict[str, Any] | None]:
    if not receipt_path.is_file() and not receipt_path.is_symlink():
        return ("missing", None)
    try:
        live = PipelineSeatStore.read_locked(receipt_path)
    except (HTTPException, OSError, ValueError):
        return ("unreadable", None)
    return ("ok", live) if isinstance(live, dict) else ("missing", None)


def recovery_generation_key(mapping: Mapping[str, Any]) -> RecoveryGenerationKey:
    """Canonical CAS key ``(requestId, agentId, heldStoreGeneration, repairRound)``."""
    return (
        str(mapping.get("requestId") or ""),
        str(mapping.get("agentId") or ""),
        mapping.get("heldStoreGeneration"),
        int(mapping.get("repairRound") or 1),
    )


def recovery_index_path(coordination_root: Path) -> Path:
    return coordination_root.resolve() / "temp" / "pipeline-recovery-index.json"


def _read_recovery_index(index_path: Path) -> dict[str, dict[str, Any]]:
    if not index_path.is_file():
        return {}
    try:
        raw = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = raw.get("entries") if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        return {}
    return {k: dict(v) for k, v in entries.items() if isinstance(k, str) and isinstance(v, dict)}


def _write_recovery_index(index_path: Path, entries: dict[str, dict[str, Any]]) -> None:
    if len(entries) > MAX_RECOVERY_INDEX_ENTRIES:
        ordered = sorted(
            entries.items(), key=lambda kv: str(kv[1].get("updatedAt") or ""), reverse=True
        )
        entries = dict(ordered[:MAX_RECOVERY_INDEX_ENTRIES])
    payload = {"schema": RECOVERY_INDEX_SCHEMA, "updatedAt": now_iso(), "entries": entries}
    atomic_write_text(index_path, json.dumps(payload, indent=2, sort_keys=True) + "\n", mode=0o600)


def _earliest_next_attempt(receipt: Mapping[str, Any]) -> str:
    if (
        str(receipt.get("status") or "") in {"starting", "running"}
        or receipt.get("supervisorReconcilePending") is True
    ):
        return ""
    rround = int(receipt.get("repairRound") or 1)
    nexts = [
        str(item.get("nextAttemptAt") or "")
        for item in (receipt.get("pipelineDeliveries") or ())
        if isinstance(item, Mapping)
        and int(item.get("repairRound") or 1) == rround
        and item.get("state") in {"pending", "uncertain"}
    ]
    return "" if (not nexts or any(not ts for ts in nexts)) else min(nexts)


def _index_entry(
    resolved: str, receipt: Mapping[str, Any], *, last_checked_at: str = ""
) -> dict[str, Any]:
    return {
        "receiptPath": resolved,
        "requestId": str(receipt.get("requestId") or ""),
        "agentId": str(receipt.get("agentId") or ""),
        "heldStoreGeneration": receipt.get("heldStoreGeneration"),
        "repairRound": int(receipt.get("repairRound") or 1),
        "status": str(receipt.get("status") or ""),
        "nextAttemptAt": _earliest_next_attempt(receipt),
        "lastCheckedAt": last_checked_at,
        "updatedAt": now_iso(),
    }


def _entry_unchanged(prior: Mapping[str, Any], candidate: Mapping[str, Any]) -> bool:
    return all(
        prior.get(k) == candidate.get(k)
        for k in (
            "requestId",
            "agentId",
            "heldStoreGeneration",
            "repairRound",
            "status",
            "nextAttemptAt",
            "lastCheckedAt",
        )
    )


def register_pipeline_recovery_path(
    coordination_root: Path,
    receipt_path: Path,
    receipt: Mapping[str, Any],
    *,
    last_checked_at: str = "",
    expected_generation: RecoveryGenerationKey | None = None,
) -> bool:
    """Durably register an active or pending-delivery generation if it still owns the path."""
    index_path = recovery_index_path(coordination_root)
    resolved = receipt_path.resolve().as_posix()
    candidate_gen = expected_generation or recovery_generation_key(receipt)
    with exclusive_file_lock(index_path, "pipeline recovery index"):
        state, live = _read_live_receipt_safe(receipt_path)
        if state != "ok" or live is None:
            return False
        if recovery_generation_key(live) != candidate_gen or not receipt_needs_recovery(live):
            return False
        new_entry = _index_entry(resolved, live, last_checked_at=last_checked_at)
        entries = _read_recovery_index(index_path)
        prior = entries.get(resolved)
        if prior is not None and _entry_unchanged(prior, new_entry):
            return True
        entries[resolved] = new_entry
        _write_recovery_index(index_path, entries)
        return True


def forget_pipeline_recovery_path(
    coordination_root: Path,
    receipt_path: Path,
    *,
    expected_generation: RecoveryGenerationKey | None = None,
) -> bool:
    """Reclaim a settled receipt entry from the bounded recovery index with optional CAS check."""
    index_path = recovery_index_path(coordination_root)
    if not index_path.is_file():
        return False
    resolved = receipt_path.resolve().as_posix()
    with exclusive_file_lock(index_path, "pipeline recovery index"):
        entries = _read_recovery_index(index_path)
        current = entries.get(resolved)
        if current is None:
            return False
        if (
            expected_generation is not None
            and recovery_generation_key(current) != expected_generation
        ):
            return False
        entries.pop(resolved, None)
        _write_recovery_index(index_path, entries)
        return True


def _has_pending_archive_retirement(receipt: Mapping[str, Any]) -> bool:
    """True while a closing seat still owes its own direct leaf-archive retirement."""
    if not is_closing_receipt(receipt):
        return False
    agent_id = nonblank_str(receipt.get("agentId"))
    if agent_id is None:
        return False
    if nonblank_str(receipt.get("pendingArchiveAgentId")) == agent_id:
        return True
    archive = receipt.get("leafArchive")
    outcomes = archive.get("outcomes") if isinstance(archive, Mapping) else None
    entry = outcomes.get(agent_id) if isinstance(outcomes, Mapping) else None
    return isinstance(entry, Mapping) and entry.get("state") == "owed"


def has_unresolved_retirement_debt(receipt: Mapping[str, Any]) -> bool:
    """True while an unretired guided seat still owes retirement, inner seats, or observer cleanup."""
    if isinstance(receipt.get("retiredBy"), dict):
        return False
    if (
        isinstance(receipt.get("retireIntent"), dict)
        or _has_pending_archive_retirement(receipt)
        or bool(pipeline_inner_seat_ids(receipt))
        or bool(pipeline_uncertain_seat_ids(receipt))
    ):
        return True
    try:
        return ObserverState.from_receipt(receipt).status in {"attached", "create_uncertain"}
    except ValueError:
        return True


def receipt_needs_recovery(receipt: Mapping[str, Any]) -> bool:
    """True while a live pipeline receipt is active, retiring with debt, or has pending deliveries."""
    if not is_guided_pipeline_receipt(receipt) or isinstance(receipt.get("retiredBy"), dict):
        return False
    if is_closing_receipt(receipt):
        return has_unresolved_retirement_debt(receipt)
    if (
        str(receipt.get("status") or "") in {"starting", "running"}
        or receipt.get("supervisorReconcilePending") is True
        or isinstance(receipt.get("retireIntent"), dict)
    ):
        return True
    rround = int(receipt.get("repairRound") or 1)
    return any(
        isinstance(item, Mapping)
        and int(item.get("repairRound") or 1) == rround
        and item.get("state") in {"pending", "uncertain"}
        for item in (receipt.get("pipelineDeliveries") or ())
    )


def rebuild_pipeline_recovery_index(
    config: McpRuntimeConfig, *, max_receipts: int = MAX_STARTUP_REBUILD_RECEIPTS
) -> int:
    """Bounded startup rebuild of the recovery index from authoritative live receipts."""
    found: dict[str, RecoveryGenerationKey] = {}
    remaining = max_receipts
    for root in receipt_roots(config.coordination_root):
        if remaining <= 0:
            break
        walk = ReceiptWalk(root)
        try:
            paths = walk.take(remaining, entry_budget=remaining * 4)
        finally:
            walk.close()
        remaining -= len(paths)
        for path_str in paths:
            path = Path(path_str)
            state, raw = _read_live_receipt_safe(path)
            if state == "ok" and raw is not None and receipt_needs_recovery(raw):
                found[path.resolve().as_posix()] = recovery_generation_key(raw)
    index_path = recovery_index_path(config.coordination_root)
    indexed = 0
    with exclusive_file_lock(index_path, "pipeline recovery index"):
        existing = _read_recovery_index(index_path)
        dirty = False
        for resolved, scanned_gen in found.items():
            state, live = _read_live_receipt_safe(Path(resolved))
            if state != "ok" or live is None or not receipt_needs_recovery(live):
                continue
            live_gen = recovery_generation_key(live)
            if live_gen != scanned_gen:
                continue
            indexed += 1
            prior = existing.get(resolved)
            if prior is not None and recovery_generation_key(prior) == live_gen:
                continue
            existing[resolved] = _index_entry(resolved, live)
            dirty = True
        if dirty or not index_path.is_file():
            _write_recovery_index(index_path, existing)
    return indexed


def _reconcile_live_or_authority(
    config: McpRuntimeConfig,
    rpath: Path,
    current: dict[str, Any],
    *,
    expected_gen: RecoveryGenerationKey,
) -> dict[str, Any] | None:
    from agents_remember.cli.pipeline.delivery_intents import (  # noqa: PLC0415
        reconcile_authority_mismatch_receipt,
    )
    from agents_remember.cli.pipeline.worker_lifecycle import (  # noqa: PLC0415
        reconcile_running_pipeline_receipt,
    )

    if str(current.get("status") or "") in {"starting", "running"}:
        before_status = current.get("status")
        reconciled = reconcile_running_pipeline_receipt(rpath, current)
        if recovery_generation_key(reconciled) != expected_gen:
            return None
        current = reconciled
        if before_status != current.get("status") and current.get("status") == "failed":
            unpublish_receipt_role_agent(config, str(current.get("agentId") or ""))
    if (
        current.get("status") == "failed"
        and current.get("stopReason") == "authority_mismatch"
        and current.get("supervisorReconcilePending") is True
        and not isinstance(current.get("retireIntent"), dict)
        and not is_closing_receipt(current)
    ):
        reconciled = reconcile_authority_mismatch_receipt(config, rpath, expected_receipt=current)
        if reconciled is not None:
            if recovery_generation_key(reconciled) != expected_gen:
                return None
            current = reconciled
    return current


def _unreadable_recovery_entry(
    rpath: Path, expected_gen: RecoveryGenerationKey, now_iso_str: str
) -> dict[str, Any]:
    req_id, agent_id, held_gen, repair_round = expected_gen
    return {
        "receiptPath": rpath.resolve().as_posix(),
        "requestId": req_id,
        "agentId": agent_id,
        "heldStoreGeneration": held_gen,
        "repairRound": repair_round,
        "lastCheckedAt": now_iso_str,
        "nextAttemptAt": (datetime.now(UTC) + timedelta(seconds=60))
        .isoformat()
        .replace("+00:00", "Z"),
        "updatedAt": now_iso_str,
    }


def _stale_or_terminal_target(
    current: dict[str, Any] | None, expected_gen: RecoveryGenerationKey
) -> bool:
    return (
        current is None
        or not is_guided_pipeline_receipt(current)
        or recovery_generation_key(current) != expected_gen
        or isinstance(current.get("retiredBy"), dict)
        or (is_closing_receipt(current) and not has_unresolved_retirement_debt(current))
    )


def _recover_one_pipeline_entry(
    config: McpRuntimeConfig, rpath: Path, now_iso_str: str, *, expected_gen: RecoveryGenerationKey
) -> dict[str, Any] | None:
    from agents_remember.cli.pipeline.delivery_intents import (  # noqa: PLC0415
        drain_pipeline_delivery_intents,
    )

    state, current = _read_live_receipt_safe(rpath)
    if state == "unreadable":
        return _unreadable_recovery_entry(rpath, expected_gen, now_iso_str)
    if _stale_or_terminal_target(current, expected_gen):
        forget_pipeline_recovery_path(
            config.coordination_root, rpath, expected_generation=expected_gen
        )
        return None
    assert current is not None
    if isinstance(current.get("retireIntent"), dict) or (
        is_closing_receipt(current) and has_unresolved_retirement_debt(current)
    ):
        return _index_entry(rpath.resolve().as_posix(), current, last_checked_at=now_iso_str)
    reconciled = _reconcile_live_or_authority(config, rpath, current, expected_gen=expected_gen)
    if reconciled is not None and reconciled.get("status") in {"completed", "failed"}:
        updated = drain_pipeline_delivery_intents(
            config, rpath, expected_receipt=reconciled, from_tick=True
        )
        if updated is not None:
            reconciled = updated
    if (
        reconciled is None
        or recovery_generation_key(reconciled) != expected_gen
        or not receipt_needs_recovery(reconciled)
    ):
        forget_pipeline_recovery_path(
            config.coordination_root, rpath, expected_generation=expected_gen
        )
        return None
    return _index_entry(rpath.resolve().as_posix(), reconciled, last_checked_at=now_iso_str)


def _commit_tick_index_updates(
    index_path: Path, updates: Mapping[str, tuple[RecoveryGenerationKey, dict[str, Any]]]
) -> None:
    with exclusive_file_lock(index_path, "pipeline recovery index"):
        latest_entries = _read_recovery_index(index_path)
        dirty = False
        for path_str, (expected_gen, new_meta) in updates.items():
            current_meta = latest_entries.get(path_str)
            if current_meta is None or recovery_generation_key(current_meta) != expected_gen:
                continue
            if not _entry_unchanged(current_meta, new_meta):
                latest_entries[path_str] = new_meta
                dirty = True
        if dirty:
            _write_recovery_index(index_path, latest_entries)


def recover_pipeline_seats_tick(
    config: McpRuntimeConfig, *, max_entries: int = MAX_RECOVERY_PER_TICK
) -> int:
    """Bounded lifespan recovery tick with CAS generation checks and fair oldest-checked rotation."""
    index_path = recovery_index_path(config.coordination_root)
    if not index_path.is_file():
        return 0
    now = datetime.now(UTC)
    now_iso_str = now.isoformat().replace("+00:00", "Z")
    with exclusive_file_lock(index_path, "pipeline recovery index"):
        entries = _read_recovery_index(index_path)
        due = [
            (str(meta.get("lastCheckedAt") or ""), path_str, recovery_generation_key(meta))
            for path_str, meta in entries.items()
            if str(meta.get("status") or "") in {"starting", "running"}
            or (ts := parse_iso(meta.get("nextAttemptAt"))) is None
            or ts <= now
        ]
    if not due:
        return 0
    due.sort(key=lambda item: (item[0], item[1]))
    updates: dict[str, tuple[RecoveryGenerationKey, dict[str, Any]]] = {}
    for _checked, path_str, expected_gen in due[:max_entries]:
        updated_entry = _recover_one_pipeline_entry(
            config, Path(path_str), now_iso_str, expected_gen=expected_gen
        )
        if updated_entry is not None:
            updates[path_str] = (expected_gen, updated_entry)
    if updates:
        _commit_tick_index_updates(index_path, updates)
    return min(len(due), max_entries)


@dataclass(frozen=True, slots=True)
class PipelineRecoveryAdapter:
    """Composition-root adapter handed to serving lifespan without serving->cli imports."""

    def startup(self, config: McpRuntimeConfig) -> None:
        rebuild_pipeline_recovery_index(config)

    def tick(self, config: McpRuntimeConfig) -> None:
        recover_pipeline_seats_tick(config)


def pipeline_recovery_ports() -> PipelineRecoveryAdapter:
    """Build the serving lifespan recovery port for guided-pipeline seats."""
    return PipelineRecoveryAdapter()


__all__ = [
    "MAX_RECOVERY_INDEX_ENTRIES",
    "MAX_RECOVERY_PER_TICK",
    "MAX_STARTUP_REBUILD_RECEIPTS",
    "RECOVERY_INDEX_SCHEMA",
    "PipelineRecoveryAdapter",
    "RecoveryGenerationKey",
    "forget_pipeline_recovery_path",
    "has_unresolved_retirement_debt",
    "pipeline_recovery_ports",
    "rebuild_pipeline_recovery_index",
    "receipt_needs_recovery",
    "recover_pipeline_seats_tick",
    "recovery_generation_key",
    "recovery_index_path",
    "register_pipeline_recovery_path",
]
