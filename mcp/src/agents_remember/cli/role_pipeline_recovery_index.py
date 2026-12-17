"""Bounded active-pipeline recovery index and lifespan recovery tick.

Tracks live starting/running guided-pipeline receipts and unresolved terminal delivery
intents in a bounded durable index under ``<coordination_root>/temp/``, rebuilt from
authoritative receipts at startup so crash recovery needs zero per-tick full scans.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agents_remember.cli.role_activity import unpublish_receipt_role_agent
from agents_remember.cli.role_pipeline_seat import (
    is_guided_pipeline_receipt,
    reconcile_running_pipeline_receipt,
)
from agents_remember.controlplane.held_store_discovery import ReceiptWalk, receipt_roots
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig

RECOVERY_INDEX_SCHEMA = "ar-pipeline-recovery-index/v1"
MAX_RECOVERY_INDEX_ENTRIES = 256
MAX_RECOVERY_PER_TICK = 16
MAX_STARTUP_REBUILD_RECEIPTS = 512


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _is_closing_receipt(receipt: Mapping[str, Any]) -> bool:
    archive = receipt.get("leafArchive")
    return isinstance(archive, Mapping) and archive.get("closing") is True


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
    return {
        str(k): dict(v) for k, v in entries.items() if isinstance(k, str) and isinstance(v, dict)
    }


def _write_recovery_index(index_path: Path, entries: dict[str, dict[str, Any]]) -> None:
    index_path.parent.mkdir(parents=True, exist_ok=True)
    if len(entries) > MAX_RECOVERY_INDEX_ENTRIES:
        ordered = sorted(
            entries.items(),
            key=lambda kv: str(kv[1].get("updatedAt") or ""),
            reverse=True,
        )[:MAX_RECOVERY_INDEX_ENTRIES]
        entries = dict(ordered)
    payload = {
        "schema": RECOVERY_INDEX_SCHEMA,
        "updatedAt": _now_iso(),
        "entries": entries,
    }
    tmp = index_path.with_name(f".{index_path.name}.{os.getpid()}.tmp")
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, index_path)


def _parse_iso_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _earliest_next_attempt(receipt: Mapping[str, Any]) -> str:
    if (
        str(receipt.get("status") or "") in {"starting", "running"}
        or receipt.get("supervisorReconcilePending") is True
    ):
        return ""
    repair_round = int(receipt.get("repairRound") or 1)
    nexts = [
        str(item.get("nextAttemptAt") or "")
        for item in (receipt.get("pipelineDeliveries") or ())
        if isinstance(item, Mapping)
        and int(item.get("repairRound") or 1) == repair_round
        and item.get("state") in {"pending", "uncertain"}
    ]
    if not nexts or any(not ts for ts in nexts):
        return ""
    return min(nexts)


def _index_entry(
    resolved: str,
    receipt: Mapping[str, Any],
    *,
    last_checked_at: str = "",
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
        "updatedAt": _now_iso(),
    }


def register_pipeline_recovery_path(
    coordination_root: Path,
    receipt_path: Path,
    receipt: Mapping[str, Any],
    *,
    last_checked_at: str = "",
) -> None:
    """Durably register an active or pending-delivery pipeline generation before RELEASE_BYTE."""
    index_path = recovery_index_path(coordination_root)
    resolved = receipt_path.resolve().as_posix()
    new_entry = _index_entry(resolved, receipt, last_checked_at=last_checked_at)
    with exclusive_file_lock(index_path, "pipeline recovery index"):
        entries = _read_recovery_index(index_path)
        prior = entries.get(resolved)
        if prior is not None and _entry_unchanged(prior, new_entry):
            return
        entries[resolved] = new_entry
        _write_recovery_index(index_path, entries)


def _entry_unchanged(prior: Mapping[str, Any], candidate: Mapping[str, Any]) -> bool:
    keys = (
        "requestId",
        "agentId",
        "heldStoreGeneration",
        "repairRound",
        "status",
        "nextAttemptAt",
        "lastCheckedAt",
    )
    return all(prior.get(k) == candidate.get(k) for k in keys)


def forget_pipeline_recovery_path(coordination_root: Path, receipt_path: Path) -> None:
    """Reclaim a settled receipt entry from the bounded recovery index."""
    index_path = recovery_index_path(coordination_root)
    if not index_path.is_file():
        return
    resolved = receipt_path.resolve().as_posix()
    with exclusive_file_lock(index_path, "pipeline recovery index"):
        entries = _read_recovery_index(index_path)
        if resolved in entries:
            entries.pop(resolved, None)
            _write_recovery_index(index_path, entries)


def receipt_needs_recovery(receipt: Mapping[str, Any]) -> bool:
    """True while a live pipeline receipt is active or carries pending/uncertain deliveries."""
    if (
        not is_guided_pipeline_receipt(receipt)
        or _is_closing_receipt(receipt)
        or isinstance(receipt.get("retiredBy"), dict)
    ):
        return False
    if str(receipt.get("status") or "") in {"starting", "running"}:
        return True
    if receipt.get("supervisorReconcilePending") is True:
        return True
    repair_round = int(receipt.get("repairRound") or 1)
    return any(
        isinstance(item, Mapping)
        and int(item.get("repairRound") or 1) == repair_round
        and item.get("state") in {"pending", "uncertain"}
        for item in (receipt.get("pipelineDeliveries") or ())
    )


def rebuild_pipeline_recovery_index(
    config: McpRuntimeConfig, *, max_receipts: int = MAX_STARTUP_REBUILD_RECEIPTS
) -> int:
    """Bounded startup rebuild of the recovery index from authoritative live receipts."""
    found: dict[str, dict[str, Any]] = {}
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
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(raw, dict) and receipt_needs_recovery(raw):
                resolved = path.resolve().as_posix()
                found[resolved] = _index_entry(resolved, raw)
    index_path = recovery_index_path(config.coordination_root)
    with exclusive_file_lock(index_path, "pipeline recovery index"):
        existing = _read_recovery_index(index_path)
        _write_recovery_index(index_path, {**existing, **found})
    return len(found)


def _reconcile_live_or_authority(
    config: McpRuntimeConfig, rpath: Path, current: dict[str, Any]
) -> dict[str, Any]:
    from agents_remember.cli.role_pipeline_notifications import (  # noqa: PLC0415
        reconcile_authority_mismatch_receipt,
    )

    if str(current.get("status") or "") in {"starting", "running"}:
        before_status = current.get("status")
        current = reconcile_running_pipeline_receipt(rpath, current)
        if before_status != current.get("status") and current.get("status") == "failed":
            unpublish_receipt_role_agent(config, str(current.get("agentId") or ""))
    if current.get("status") == "failed" and current.get("supervisorReconcilePending") is True:
        reconciled = reconcile_authority_mismatch_receipt(config, rpath)
        if reconciled is not None:
            current = reconciled
    return current


def _recover_one_pipeline_entry(
    config: McpRuntimeConfig, rpath: Path, now_iso: str
) -> dict[str, Any] | None:
    from agents_remember.cli.role_pipeline_notifications import (  # noqa: PLC0415
        drain_pipeline_delivery_intents,
    )

    if not rpath.is_file():
        forget_pipeline_recovery_path(config.coordination_root, rpath)
        return None
    try:
        current = json.loads(rpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        retry_at = (datetime.now(UTC) + timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
        return {
            "receiptPath": rpath.resolve().as_posix(),
            "lastCheckedAt": now_iso,
            "nextAttemptAt": retry_at,
            "updatedAt": now_iso,
        }
    if not isinstance(current, dict) or not is_guided_pipeline_receipt(current):
        forget_pipeline_recovery_path(config.coordination_root, rpath)
        return None
    current = _reconcile_live_or_authority(config, rpath, current)
    if current.get("status") in {"completed", "failed"}:
        updated = drain_pipeline_delivery_intents(config, rpath, from_tick=True)
        if updated is not None:
            current = updated
    if not receipt_needs_recovery(current):
        forget_pipeline_recovery_path(config.coordination_root, rpath)
        return None
    return _index_entry(rpath.resolve().as_posix(), current, last_checked_at=now_iso)


def _entry_is_due(meta: Mapping[str, Any], now: datetime) -> bool:
    if str(meta.get("status") or "") in {"starting", "running"}:
        return True
    next_dt = _parse_iso_ts(meta.get("nextAttemptAt"))
    return next_dt is None or next_dt <= now


def recover_pipeline_seats_tick(
    config: McpRuntimeConfig, *, max_entries: int = MAX_RECOVERY_PER_TICK
) -> int:
    """Bounded lifespan recovery tick with fair oldest-checked rotation and backoff quiescence."""
    index_path = recovery_index_path(config.coordination_root)
    if not index_path.is_file():
        return 0
    entries = _read_recovery_index(index_path)
    if not entries:
        return 0
    now = datetime.now(UTC)
    now_iso = now.isoformat().replace("+00:00", "Z")
    due = [
        (str(meta.get("lastCheckedAt") or ""), path_str)
        for path_str, meta in entries.items()
        if _entry_is_due(meta, now)
    ]
    if not due:
        return 0
    due.sort()
    processed = 0
    updates: dict[str, dict[str, Any]] = {}
    for _checked, path_str in due[:max_entries]:
        processed += 1
        updated_entry = _recover_one_pipeline_entry(config, Path(path_str), now_iso)
        if updated_entry is not None:
            updates[path_str] = updated_entry
    if updates:
        with exclusive_file_lock(index_path, "pipeline recovery index"):
            latest_entries = _read_recovery_index(index_path)
            dirty = False
            for path_str, new_meta in updates.items():
                if path_str in latest_entries and not _entry_unchanged(
                    latest_entries[path_str], new_meta
                ):
                    latest_entries[path_str] = new_meta
                    dirty = True
            if dirty:
                _write_recovery_index(index_path, latest_entries)
    return processed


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
    "forget_pipeline_recovery_path",
    "pipeline_recovery_ports",
    "rebuild_pipeline_recovery_index",
    "receipt_needs_recovery",
    "recover_pipeline_seats_tick",
    "recovery_index_path",
    "register_pipeline_recovery_path",
]
