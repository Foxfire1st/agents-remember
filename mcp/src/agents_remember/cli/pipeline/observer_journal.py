"""State-root append-only JSONL journal and locked ``0o600`` observer binding persistence.

Owns private AR state-root path containment, symlink and ``O_NOFOLLOW`` checks, locked
atomic observer binding writes, allowlist event sanitization, and torn-tail repair.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.cli.pipeline.seat_store import PipelineError, now_iso
from agents_remember.kernel.atomic_write import atomic_write_text
from agents_remember.kernel.file_lock import exclusive_file_lock, lock_path_for

OBSERVER_BINDING_SCHEMA = "ar-pipeline-observer-binding/v1"
PIPELINE_JOURNAL_SCHEMA = "ar-pipeline-chat-event/v1"

_TAIL_SCAN_BYTES = 65_536
_MAX_STRING_CHARS = 1000
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_ALLOWED_EVENT_KEYS = frozenset(
    {
        "kind",
        "eventId",
        "seq",
        "ts",
        "timestamp",
        "runId",
        "round",
        "repairRound",
        "reviewRound",
        "stage",
        "callId",
        "phase",
        "slice",
        "sliceLabel",
        "gate",
        "ok",
        "passed",
        "summary",
        "state",
        "status",
        "stopReason",
        "internalReason",
        "reason",
        "detail",
        "finalLine",
        "error",
        "errorCategory",
        "promptTokens",
        "completionTokens",
        "cachedTokens",
        "budget",
        "elapsedSeconds",
        "seconds",
        "retriesUsed",
        "retryCategory",
        "retryField",
        "blockingCount",
        "candidates",
        "judgments",
        "refusalCount",
        "reportCount",
        "newReportCount",
        "seatRotation",
        "seatRotations",
        "retainedTokens",
        "billedTokens",
        "counts",
        "findings",
        "findingIds",
        "recipientRole",
        "purpose",
        "deliveryState",
        "reviewerState",
        "managerState",
        "senderRole",
        "senderAgentId",
        "intakeMode",
        "leafId",
        "profileName",
        "backendModel",
        "openIntentId",
        "verdict",
        "memoryTree",
        "codeTree",
        "reportPath",
        "computationOk",
        "evidenceFlushed",
        "innerSeatsArchived",
        "handoffDelivered",
        "warning",
    }
)


class ObserverAttachError(PipelineError):
    """Fail-closed error while opening, confirming, or resuming the observer chat seat."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        create_uncertain: bool = False,
        attempt_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.create_uncertain = create_uncertain
        self.attempt_id = attempt_id


@dataclass(frozen=True, slots=True)
class ObserverBindingSpec:
    """Identity and paths recorded in one per-agent observer binding file."""

    agent_id: str
    request_id: str
    journal_path: Path
    receipt_path: Path
    leaf_id: str
    profile_name: str
    profile_model: str | None = None
    report_path: str | None = None
    held_store_generation: int = 0
    closed: bool = False


def ar_state_root() -> Path:
    """Resolve the AR state root honoring ``XDG_STATE_HOME``."""
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return (base / "agents-remember").resolve()


def require_safe_id(raw: str, label: str) -> str:
    cleaned = raw.strip()
    if not cleaned or ".." in cleaned or not _SAFE_ID_RE.fullmatch(cleaned):
        raise ObserverAttachError(
            "observer_invalid_id", f"Refusing unsafe observer {label}: {raw!r}"
        )
    return cleaned


def reject_symlink_chain(path: Path, root: Path) -> None:
    current, root_resolved = path, root.resolve()
    while True:
        if current.is_symlink():
            raise ObserverAttachError(
                "observer_state_symlink", f"Refusing symlinked observer state path: {current}"
            )
        if current in {root, root_resolved, current.parent}:
            break
        current = current.parent


def ensure_private_dir(path: Path) -> Path:
    if path.is_symlink():
        raise ObserverAttachError(
            "observer_state_symlink", f"Refusing symlinked observer state directory: {path}"
        )
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ObserverAttachError(
            "observer_state_symlink", f"Refusing symlinked observer state directory: {path}"
        )
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)
    return path


def pipeline_journal_dir() -> Path:
    return ensure_private_dir(ar_state_root() / "pipeline-journals")


def pipeline_binding_dir() -> Path:
    return ensure_private_dir(pipeline_journal_dir() / "bindings")


def pipeline_journal_path(agent_id: str, request_id: str) -> Path:
    jdir = pipeline_journal_dir()
    candidate = (
        jdir
        / f"{require_safe_id(agent_id, 'agentId')}_{require_safe_id(request_id, 'requestId')}.jsonl"
    )
    reject_symlink_chain(candidate, ar_state_root())
    if candidate.parent.resolve() != jdir.resolve():
        raise ObserverAttachError("observer_invalid_id", f"Escaped journal path: {candidate}")
    return candidate


def pipeline_binding_path(agent_id: str) -> Path:
    bdir = pipeline_binding_dir()
    candidate = bdir / f"{require_safe_id(agent_id, 'agentId')}.json"
    reject_symlink_chain(candidate, ar_state_root())
    if candidate.parent.resolve() != bdir.resolve():
        raise ObserverAttachError("observer_invalid_id", f"Escaped binding path: {candidate}")
    return candidate


def _atomic_write_private_json(path: Path, payload: Mapping[str, Any]) -> None:
    ensure_private_dir(path.parent)
    if path.is_symlink():
        raise ObserverAttachError(
            "observer_state_symlink", f"Refusing symlinked observer state file: {path}"
        )
    body = json.dumps(dict(payload), indent=2, sort_keys=True) + "\n"
    atomic_write_text(path, body, mode=0o600)


def binding_spec_from_receipt(
    receipt: Mapping[str, Any], *, journal_path: Path, receipt_path: Path, closed: bool = False
) -> ObserverBindingSpec:
    """Build an ``ObserverBindingSpec`` from a guided-pipeline Curator receipt."""
    raw_spec = receipt.get("pipelineLaunchSpec")
    spec: Mapping[str, Any] = raw_spec if isinstance(raw_spec, Mapping) else {}
    raw_report = receipt.get("report")
    report: Mapping[str, Any] = raw_report if isinstance(raw_report, Mapping) else {}
    raw_model, raw_rep = spec.get("profileModel"), report.get("canonicalPath") or report.get("path")
    gen = receipt.get("heldStoreGeneration")
    return ObserverBindingSpec(
        agent_id=str(receipt.get("agentId") or ""),
        request_id=str(receipt.get("requestId") or ""),
        journal_path=journal_path,
        receipt_path=receipt_path,
        leaf_id=str(spec.get("leafId") or "leaf"),
        profile_name=str(receipt.get("pipelineProfile") or spec.get("profileName") or "unknown"),
        profile_model=raw_model if isinstance(raw_model, str) and raw_model else None,
        report_path=raw_rep if isinstance(raw_rep, str) and raw_rep else None,
        held_store_generation=gen if isinstance(gen, int) else 0,
        closed=closed,
    )


def write_observer_binding(spec: ObserverBindingSpec) -> Path:
    """Write or update the locked ``0o600`` per-agent observer binding under AR state root."""
    binding_path = pipeline_binding_path(spec.agent_id)
    if lock_path_for(binding_path).is_symlink():
        raise ObserverAttachError(
            "observer_state_symlink",
            f"Refusing symlinked observer binding lock: {lock_path_for(binding_path)}",
        )
    with exclusive_file_lock(binding_path, "pipeline observer binding"):
        reject_symlink_chain(binding_path, ar_state_root())
        _atomic_write_private_json(
            binding_path,
            {
                "schema": OBSERVER_BINDING_SCHEMA,
                "agentId": spec.agent_id,
                "requestId": spec.request_id,
                "leafId": spec.leaf_id,
                "heldStoreGeneration": spec.held_store_generation,
                "journalPath": spec.journal_path.resolve().as_posix(),
                "receiptPath": spec.receipt_path.resolve().as_posix(),
                "profileName": spec.profile_name,
                "profileModel": spec.profile_model,
                "reportPath": spec.report_path,
                "closed": spec.closed,
                "updatedAt": now_iso(),
            },
        )
    return binding_path


def _resolve_contained_binding_path(receipt: Mapping[str, Any]) -> Path | None:
    raw = receipt.get("observerBindingPath")
    try:
        if isinstance(raw, str) and raw.strip():
            candidate = Path(raw)
        elif isinstance(receipt.get("agentId"), str) and receipt["agentId"]:
            candidate = pipeline_binding_path(receipt["agentId"])
        else:
            return None
        reject_symlink_chain(candidate, ar_state_root())
        bdir = pipeline_binding_dir().resolve()
        resolved = candidate.resolve()
        return resolved if resolved.parent == bdir and resolved.is_relative_to(bdir) else None
    except (OSError, ObserverAttachError):
        return None


def _close_binding_under_lock(binding_path: Path) -> bool:
    try:
        reject_symlink_chain(binding_path, ar_state_root())
        if not binding_path.is_file() or binding_path.is_symlink():
            return False
        current = json.loads(binding_path.read_text(encoding="utf-8"))
        if not isinstance(current, dict):
            return False
        if current.get("closed") is True:
            return True
        current.update(closed=True, closedAt=now_iso())
        _atomic_write_private_json(binding_path, current)
        return True
    except (OSError, ValueError):
        return False


def mark_observer_binding_closed(receipt: Mapping[str, Any]) -> bool:
    """Mark an observer binding closed under lock without deleting its append-only journal."""
    binding_path = _resolve_contained_binding_path(receipt)
    if (
        binding_path is None
        or lock_path_for(binding_path).is_symlink()
        or not binding_path.is_file()
    ):
        return False
    with exclusive_file_lock(binding_path, "pipeline observer binding"):
        return _close_binding_under_lock(binding_path)


def remove_refused_observer_artifacts(journal_path: Path | None, binding_path: Path | None) -> None:
    """Clean up binding, journal, and sibling locks created for a refused initial open."""
    for target in (binding_path, journal_path):
        if target is None:
            continue
        for candidate in (target, lock_path_for(target)):
            with contextlib.suppress(OSError):
                if candidate.exists() and not candidate.is_symlink():
                    candidate.unlink()


def _sanitize_scalar(value: object) -> object:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:_MAX_STRING_CHARS]
    if isinstance(value, (list, tuple)):
        return [_sanitize_scalar(item) for item in value[:50]]
    if isinstance(value, Mapping):
        return {
            str(k): (v[:_MAX_STRING_CHARS] if isinstance(v, str) else v)
            for k, v in list(value.items())[:50]
            if v is None or isinstance(v, (bool, int, float, str))
        }
    return str(value)[:_MAX_STRING_CHARS]


def sanitize_journal_event(event: Mapping[str, Any]) -> dict[str, Any]:
    """Keep strictly allowlisted summary/status fields; never persist prompts or secrets."""
    return {
        k: _sanitize_scalar(v)
        for k, v in event.items()
        if k in _ALLOWED_EVENT_KEYS and v is not None
    }


def _read_tail_bytes_nofollow(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        return b""
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return b""
    try:
        size = os.fstat(fd).st_size
        if size <= 0:
            return b""
        if size > _TAIL_SCAN_BYTES:
            os.lseek(fd, size - _TAIL_SCAN_BYTES, os.SEEK_SET)
        chunks: list[bytes] = []
        while block := os.read(fd, 16_384):
            chunks.append(block)
        return b"".join(chunks)
    except OSError:
        return b""
    finally:
        os.close(fd)


def _read_last_seq(path: Path) -> int:
    for raw_line in reversed(_read_tail_bytes_nofollow(path).splitlines()):
        stripped = raw_line.strip()
        if not stripped:
            continue
        with contextlib.suppress(UnicodeDecodeError, ValueError):
            row = json.loads(stripped.decode("utf-8"))
            if isinstance(row, dict) and isinstance(row.get("seq"), int) and row["seq"] > 0:
                return row["seq"]
    return 0


def _repair_torn_tail_if_needed(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        return
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDWR | _O_NOFOLLOW)
        try:
            size = os.fstat(fd).st_size
            if size > 0:
                os.lseek(fd, size - 1, os.SEEK_SET)
                if os.read(fd, 1) != b"\n":
                    os.lseek(fd, 0, os.SEEK_END)
                    os.write(fd, b"\n")
                    os.fsync(fd)
        finally:
            os.close(fd)


def _normalize_gate_or_call(kind: str, payload: dict[str, Any]) -> None:
    if kind == "gate_checked":
        if "ok" in payload and "passed" not in payload:
            payload["passed"] = bool(payload["ok"])
        if "summary" not in payload:
            parts = [
                f"{k}={payload[k]}"
                for k in ("status", "blockingCount", "candidates", "judgments", "refusalCount")
                if k in payload
            ]
            if parts:
                payload["summary"] = ", ".join(parts)
    elif kind == "call_completed":
        retries = payload.get("retriesUsed")
        if isinstance(retries, int) and retries > 0:
            payload.setdefault("retryCategory", "retry")
            payload.setdefault("retryField", f"retries={retries}")
        if payload.get("ok") is False and "error" in payload:
            payload.setdefault("errorCategory", payload["error"])


def _normalize_event_payload(kind: str, sanitized: Mapping[str, Any]) -> dict[str, Any]:
    skip = {"kind", "eventId", "seq", "ts", "timestamp", "runId", "round", "repairRound"}
    payload = {k: v for k, v in sanitized.items() if k not in skip}
    for src, dst in (
        ("sliceLabel", "slice"),
        ("seconds", "elapsedSeconds"),
        ("findings", "findingIds"),
    ):
        if src in payload and dst not in payload:
            payload[dst] = payload[src]
    if kind in {"gate_checked", "call_completed"}:
        _normalize_gate_or_call(kind, payload)
    elif kind == "message_received" and "detail" in payload:
        payload.setdefault("reason", payload["detail"])
    elif kind in {"run_terminal", "round_finished"} and "detail" in payload:
        payload.setdefault("finalLine", payload["detail"])
    elif kind == "delivery_updated":
        role = str(payload.get("recipientRole") or "").lower()
        state = str(payload.get("deliveryState") or "")
        if role in {"reviewer", "manager"} and state:
            payload.setdefault(f"{role}State", state)
    return payload


class PipelineJournalWriter:
    """Append-only ``0o600`` JSONL event sink safe across sibling pipeline processes."""

    def __init__(
        self, journal_path: Path, request_id: str, *, agent_id: str = "", default_round: int = 1
    ) -> None:
        self._path = journal_path
        self._agent_id = agent_id or journal_path.stem.split("_", 1)[0]
        self._request_id = request_id
        self._default_round = default_round

    @property
    def path(self) -> Path:
        return self._path

    def append(self, kind: str, **fields: Any) -> str:
        """Append one sanitized event row under a short lock and return its ``eventId``."""
        ensure_private_dir(self._path.parent)
        reject_symlink_chain(self._path, ar_state_root())
        if lock_path_for(self._path).is_symlink():
            raise ObserverAttachError(
                "observer_state_symlink",
                f"Refusing symlinked observer journal lock: {lock_path_for(self._path)}",
            )
        sanitized = sanitize_journal_event({"kind": kind, **fields})
        repair_round = sanitized.get("repairRound") or sanitized.get("round") or self._default_round
        run_id_raw = sanitized.get("runId")
        run_id = run_id_raw if isinstance(run_id_raw, str) and run_id_raw else None
        payload = _normalize_event_payload(kind, sanitized)
        # Pass the .jsonl path so exclusive_file_lock derives .jsonl.lock (never .lock.lock).
        with exclusive_file_lock(self._path, "pipeline observer journal"):
            if self._path.is_symlink():
                raise ObserverAttachError(
                    "observer_state_symlink",
                    f"Refusing symlinked observer journal file: {self._path}",
                )
            _repair_torn_tail_if_needed(self._path)
            seq = _read_last_seq(self._path) + 1
            event_id = str(sanitized.get("eventId") or f"ev-{self._request_id[:8]}-{seq:06d}")
            row = {
                "schema": PIPELINE_JOURNAL_SCHEMA,
                "seq": seq,
                "eventId": event_id,
                "timestamp": now_iso(),
                "agentId": self._agent_id,
                "requestId": self._request_id,
                "repairRound": repair_round if isinstance(repair_round, int) else 1,
                "runId": run_id,
                "type": kind,
                "payload": payload,
            }
            line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
            fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | _O_NOFOLLOW, 0o600)
            try:
                os.write(fd, line)
                os.fsync(fd)
            finally:
                os.close(fd)
        return event_id

    def emit(self, event: Mapping[str, Any]) -> None:
        self.append(
            str(event.get("kind") or "status"), **{k: v for k, v in event.items() if k != "kind"}
        )


def journal_writer_for_receipt(receipt: Mapping[str, Any]) -> PipelineJournalWriter | None:
    """Build a journal writer for a receipt carrying a valid state-root journal path."""
    raw_path = receipt.get("observerJournalPath") or receipt.get("journalPath")
    req_id = str(receipt.get("requestId") or "").strip()
    agent_id = str(receipt.get("agentId") or "").strip()
    if not isinstance(raw_path, str) or not raw_path.strip() or not req_id:
        return None
    try:
        safe_req = require_safe_id(req_id, "requestId")
        safe_agent = require_safe_id(agent_id, "agentId") if agent_id else ""
        journal = Path(raw_path)
        reject_symlink_chain(journal, ar_state_root())
        resolved = journal.resolve()
        if not resolved.is_relative_to(pipeline_journal_dir().resolve()):
            return None
    except (OSError, ObserverAttachError):
        return None
    return PipelineJournalWriter(
        resolved, safe_req, agent_id=safe_agent, default_round=int(receipt.get("repairRound") or 1)
    )


def emit_journal_event_for_receipt(
    receipt: Mapping[str, Any], kind: str, **fields: Any
) -> str | None:
    """Best-effort lifecycle event append for receipts that have an active journal."""
    writer = journal_writer_for_receipt(receipt)
    if writer is None:
        return None
    try:
        return writer.append(kind, **fields)
    except Exception:
        return None
