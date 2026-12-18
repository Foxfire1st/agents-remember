"""State-root append-only JSONL journal and observer binding persistence for guided-pipeline Curators.

Owns private ``0o600`` AR state-root journal and per-agent binding files, safe path-component and
symlink/``O_NOFOLLOW`` checks, allowlist sanitization, and torn-tail newline repair.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agents_remember.kernel.file_lock import exclusive_file_lock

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


class ObserverAttachError(RuntimeError):
    """Fail-closed error while opening, confirming, or resuming the observer chat seat."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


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


def now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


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
    current = path
    root_resolved = root.resolve()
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
    safe_agent = require_safe_id(agent_id, "agentId")
    safe_req = require_safe_id(request_id, "requestId")
    jdir = pipeline_journal_dir()
    candidate = jdir / f"{safe_agent}_{safe_req}.jsonl"
    reject_symlink_chain(candidate, ar_state_root())
    if candidate.parent.resolve() != jdir.resolve():
        raise ObserverAttachError("observer_invalid_id", f"Escaped journal path: {candidate}")
    return candidate


def pipeline_binding_path(agent_id: str) -> Path:
    safe_agent = require_safe_id(agent_id, "agentId")
    bdir = pipeline_binding_dir()
    candidate = bdir / f"{safe_agent}.json"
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
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    if tmp.is_symlink():
        raise ObserverAttachError(
            "observer_state_symlink", f"Refusing symlinked observer temp file: {tmp}"
        )
    encoded = (json.dumps(dict(payload), indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _O_NOFOLLOW, 0o600)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def write_observer_binding(spec: ObserverBindingSpec) -> Path:
    """Write or update the ``0o600`` per-agent observer binding file under AR state root."""
    binding_path = pipeline_binding_path(spec.agent_id)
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


def mark_observer_binding_closed(receipt: Mapping[str, Any]) -> None:
    """Mark an observer binding closed without deleting its append-only journal."""
    raw = receipt.get("observerBindingPath")
    binding_path = (
        Path(raw)
        if isinstance(raw, str) and raw.strip()
        else (
            pipeline_binding_dir() / f"{receipt['agentId']}.json"
            if isinstance(receipt.get("agentId"), str) and receipt.get("agentId")
            else None
        )
    )
    if binding_path is None or not binding_path.is_file() or binding_path.is_symlink():
        return
    try:
        current = json.loads(binding_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(current, dict) or current.get("closed") is True:
        return
    current["closed"] = True
    current["closedAt"] = now_iso()
    with contextlib.suppress(OSError):
        _atomic_write_private_json(binding_path, current)


def remove_refused_observer_artifacts(journal_path: Path | None, binding_path: Path | None) -> None:
    """Clean up binding and journal created for a refused or aborted initial open."""
    for target in (binding_path, journal_path):
        if target is None:
            continue
        with contextlib.suppress(OSError):
            if target.exists() and not target.is_symlink():
                target.unlink()
        if target.suffix == ".jsonl":
            with contextlib.suppress(OSError):
                target.with_suffix(".jsonl.lock").unlink()


def _sanitize_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:_MAX_STRING_CHARS]
    if isinstance(value, (list, tuple)):
        return [_sanitize_scalar(item) for item in value[:50]]
    if isinstance(value, Mapping):
        clean: dict[str, Any] = {}
        for k, v in list(value.items())[:50]:
            key = str(k)
            if isinstance(v, (bool, int, float)) or v is None:
                clean[key] = v
            elif isinstance(v, str):
                clean[key] = v[:_MAX_STRING_CHARS]
        return clean
    return str(value)[:_MAX_STRING_CHARS]


def sanitize_journal_event(event: Mapping[str, Any]) -> dict[str, Any]:
    """Keep strictly allowlisted summary/status fields; never persist prompts or secrets."""
    out: dict[str, Any] = {}
    for key, value in event.items():
        if key not in _ALLOWED_EVENT_KEYS or value is None:
            continue
        out[key] = _sanitize_scalar(value)
    return out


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
    chunk = _read_tail_bytes_nofollow(path)
    if not chunk:
        return 0
    for raw_line in reversed(chunk.splitlines()):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if isinstance(row, dict) and isinstance(row.get("seq"), int) and row["seq"] > 0:
            return row["seq"]
    return 0


def _repair_torn_tail_if_needed(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        return
    try:
        fd = os.open(path, os.O_RDWR | _O_NOFOLLOW)
    except OSError:
        return
    try:
        size = os.fstat(fd).st_size
        if size <= 0:
            return
        os.lseek(fd, size - 1, os.SEEK_SET)
        if os.read(fd, 1) != b"\n":
            os.lseek(fd, 0, os.SEEK_END)
            os.write(fd, b"\n")
            os.fsync(fd)
    except OSError:
        return
    finally:
        os.close(fd)


def _normalize_gate_checked(payload: dict[str, Any]) -> None:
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


def _normalize_call_completed(payload: dict[str, Any]) -> None:
    retries = payload.get("retriesUsed")
    if isinstance(retries, int) and retries > 0:
        payload.setdefault("retryCategory", "retry")
        payload.setdefault("retryField", f"retries={retries}")
    if payload.get("ok") is False and "error" in payload:
        payload.setdefault("errorCategory", payload["error"])


def _normalize_kind_fields(kind: str, payload: dict[str, Any]) -> None:
    if kind == "gate_checked":
        _normalize_gate_checked(payload)
    elif kind == "message_received" and "detail" in payload:
        payload.setdefault("reason", payload["detail"])
    elif kind in {"run_terminal", "round_finished"} and "detail" in payload:
        payload.setdefault("finalLine", payload["detail"])
    elif kind == "delivery_updated":
        role = str(payload.get("recipientRole") or "").lower()
        state = str(payload.get("deliveryState") or "")
        if role in {"reviewer", "manager"} and state:
            payload.setdefault(f"{role}State", state)
    elif kind == "call_completed":
        _normalize_call_completed(payload)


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
    _normalize_kind_fields(kind, payload)
    return payload


class PipelineJournalWriter:
    """Append-only ``0o600`` JSONL event sink safe across sibling pipeline processes."""

    def __init__(
        self,
        journal_path: Path,
        request_id: str,
        *,
        agent_id: str = "",
        default_round: int = 1,
    ) -> None:
        self._path = journal_path
        self._lock_path = journal_path.with_suffix(".jsonl.lock")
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
        if self._lock_path.is_symlink():
            raise ObserverAttachError(
                "observer_state_symlink",
                f"Refusing symlinked observer journal lock: {self._lock_path}",
            )
        sanitized = sanitize_journal_event({"kind": kind, **fields})
        repair_round = sanitized.get("repairRound") or sanitized.get("round") or self._default_round
        run_id_raw = sanitized.get("runId")
        run_id = run_id_raw if isinstance(run_id_raw, str) and run_id_raw else None
        payload = _normalize_event_payload(kind, sanitized)
        with exclusive_file_lock(self._lock_path, "pipeline observer journal"):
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
                "repairRound": int(repair_round) if isinstance(repair_round, int) else 1,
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
        kind = str(event.get("kind") or "status")
        fields = {k: v for k, v in event.items() if k != "kind"}
        self.append(kind, **fields)


def journal_writer_for_receipt(receipt: Mapping[str, Any]) -> PipelineJournalWriter | None:
    """Build a journal writer for a receipt that records a valid state-root ``journalPath``."""
    raw_path = receipt.get("journalPath")
    req_id = str(receipt.get("requestId") or "").strip()
    agent_id = str(receipt.get("agentId") or "").strip()
    if not isinstance(raw_path, str) or not raw_path.strip() or not req_id:
        return None
    try:
        safe_req = require_safe_id(req_id, "requestId")
        safe_agent = require_safe_id(agent_id, "agentId") if agent_id else ""
    except ObserverAttachError:
        return None
    journal = Path(raw_path)
    try:
        root = ar_state_root()
        reject_symlink_chain(journal, root)
        resolved = journal.resolve()
        if not resolved.is_relative_to(pipeline_journal_dir().resolve()):
            return None
    except (OSError, ObserverAttachError):
        return None
    return PipelineJournalWriter(
        resolved,
        safe_req,
        agent_id=safe_agent,
        default_round=int(receipt.get("repairRound") or 1),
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


__all__ = [
    "OBSERVER_BINDING_SCHEMA",
    "PIPELINE_JOURNAL_SCHEMA",
    "ObserverAttachError",
    "ObserverBindingSpec",
    "PipelineJournalWriter",
    "ar_state_root",
    "emit_journal_event_for_receipt",
    "ensure_private_dir",
    "journal_writer_for_receipt",
    "mark_observer_binding_closed",
    "now_iso",
    "pipeline_binding_dir",
    "pipeline_binding_path",
    "pipeline_journal_dir",
    "pipeline_journal_path",
    "reject_symlink_chain",
    "remove_refused_observer_artifacts",
    "require_safe_id",
    "sanitize_journal_event",
    "write_observer_binding",
]
