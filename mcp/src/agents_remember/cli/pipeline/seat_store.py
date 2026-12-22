"""Single-writer receipt state machine and seat ledgers for guided-pipeline Curators.

Sole owner of ``role execution receipt`` locking and persistence for ``cli/pipeline/``.
Models typed seat phases, observer attachment/uncertainty, and inner Cloud seat tracking
so invalid phases or conflicting receipt flags are rejected on read and impossible on write.
"""

from __future__ import annotations

import contextlib
import copy
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal, TypedDict, Unpack, cast

from agents_remember.errors import AgentsRememberError
from agents_remember.kernel._agentic_settings_core import (
    CURATOR_PIPELINE_HARNESS,
    CuratorProfileSettings,
)
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.models.curation_pipeline import CuratorPipelineProfile

GUIDED_PIPELINE_EXECUTION_KIND: Final = "guided-curation-pipeline"
SeatPhase = Literal[
    "held", "starting", "running", "completed", "failed", "rejected", "retired", "stopped"
]
SEAT_PHASES: Final[frozenset[str]] = frozenset(
    ("held", "starting", "running", "completed", "failed", "rejected", "retired", "stopped")
)
ObserverStatus = Literal["unattached", "attached", "create_uncertain", "archived"]

_STRANDED_STARTING_SECONDS: Final = 60.0
_OBSERVER_STATUSES: Final = frozenset(("unattached", "attached", "create_uncertain", "archived"))
_PASEO_AGENT_KIND: Final = "paseo-agent"
_INNER_CREATE_EVENTS: Final = frozenset(("minted", "created"))
_INNER_CLEANUP_EVENTS: Final = frozenset(("archived", "uncertain", "lost"))


class PipelineError(AgentsRememberError):
    """Base domain error for guided-curation-pipeline CLI operations."""


class PipelineReceiptError(PipelineError):
    """Invalid receipt schema, seat phase, or observer state on a pipeline receipt."""


class PipelineExecutionError(PipelineError):
    """Authority, identity, or lifecycle failure during guided-pipeline execution."""


def now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def nonblank_str(value: object) -> str | None:
    if isinstance(value, str) and (cleaned := value.strip()):
        return cleaned
    return None


def first_str(*values: object, default: str = "") -> str:
    return next((v for v in values if isinstance(v, str) and v), default)


def validate_seat_phase(value: object) -> SeatPhase:
    if isinstance(value, str) and value in SEAT_PHASES:
        return cast(SeatPhase, value)
    raise PipelineReceiptError(f"Invalid guided-pipeline seat phase: {value!r}")


def _clean_str_ids(raw: object) -> list[str]:
    return (
        sorted({item for item in raw if isinstance(item, str) and item})
        if isinstance(raw, list)
        else []
    )


def _same_process_triple(cur_proc: object, exp_proc: object) -> bool:
    return (
        isinstance(cur_proc, Mapping)
        and isinstance(exp_proc, Mapping)
        and cur_proc.get("pid") == exp_proc.get("pid")
        and cur_proc.get("startTicks") == exp_proc.get("startTicks")
        and cur_proc.get("bootId") == exp_proc.get("bootId")
    )


def _resolve_observer_status(
    receipt: Mapping[str, Any], *, host_exists: bool, host_uncertain: bool, archived_at: str | None
) -> ObserverStatus:
    raw_state = receipt.get("observerState")
    if isinstance(raw_state, str) and raw_state:
        if raw_state not in _OBSERVER_STATUSES:
            raise PipelineReceiptError(f"Unknown observerState on pipeline receipt: {raw_state!r}")
        conflict = (
            (raw_state == "attached" and host_uncertain)
            or (raw_state == "create_uncertain" and host_exists)
            or (raw_state == "unattached" and (host_exists or host_uncertain))
        )
        if conflict:
            raise PipelineReceiptError(
                f"Conflicting observer receipt state for observerState={raw_state!r}"
            )
        resolved = "archived" if raw_state == "attached" and archived_at is not None else raw_state
        return cast(ObserverStatus, resolved)
    if archived_at is not None:
        return "archived"
    if host_uncertain:
        return "create_uncertain"
    return "attached" if host_exists else "unattached"


@dataclass(frozen=True, slots=True)
class ObserverState:
    """Validated outer Paseo observer seat state on a pipeline receipt."""

    status: ObserverStatus = "unattached"
    attempt_id: str | None = None
    journal_path: str | None = None
    binding_path: str | None = None
    archived_at: str | None = None

    def __post_init__(self) -> None:
        if self.status not in _OBSERVER_STATUSES:
            raise PipelineReceiptError(f"Invalid observer status: {self.status!r}")

    @classmethod
    def from_receipt(cls, receipt: Mapping[str, Any]) -> ObserverState:
        """Read observer state strictly, rejecting conflicting existence/uncertainty flags."""
        host_exists = receipt.get("hostAgentExists") is True
        host_uncertain = receipt.get("hostAgentUncertain") is True
        if host_exists and host_uncertain:
            raise PipelineReceiptError(
                "Conflicting observer receipt state: hostAgentExists=True and "
                "hostAgentUncertain=True cannot both be set."
            )
        archived_at = nonblank_str(receipt.get("observerArchivedAt")) or nonblank_str(
            receipt.get("outerObserverArchivedAt")
        )
        status = _resolve_observer_status(
            receipt,
            host_exists=host_exists,
            host_uncertain=host_uncertain,
            archived_at=archived_at,
        )
        journal_path = nonblank_str(receipt.get("observerJournalPath")) or nonblank_str(
            receipt.get("journalPath")
        )
        return cls(
            status=status,
            attempt_id=nonblank_str(receipt.get("observerAttemptId")),
            journal_path=journal_path,
            binding_path=nonblank_str(receipt.get("observerBindingPath")),
            archived_at=archived_at if status == "archived" else None,
        )

    def apply_to_receipt(
        self, receipt: dict[str, Any], *, execution: Mapping[str, Any] | None = None
    ) -> None:
        """Apply observer state onto ``receipt``, making conflicting flags impossible."""
        receipt["observerState"] = self.status
        receipt["hostAgentExists"] = self.status == "attached"
        receipt["hostAgentUncertain"] = self.status == "create_uncertain"
        if self.attempt_id is not None:
            receipt["observerAttemptId"] = self.attempt_id
        else:
            receipt.pop("observerAttemptId", None)
        if self.journal_path is not None:
            receipt["observerJournalPath"] = receipt["journalPath"] = self.journal_path
        if self.binding_path is not None:
            receipt["observerBindingPath"] = self.binding_path
        if self.status == "archived":
            ts = self.archived_at or now_iso()
            receipt["observerArchivedAt"] = receipt["outerObserverArchivedAt"] = ts
        else:
            receipt.pop("observerArchivedAt", None)
            receipt.pop("outerObserverArchivedAt", None)
        self._apply_execution(receipt, execution=execution)

    def _apply_execution(
        self, receipt: dict[str, Any], *, execution: Mapping[str, Any] | None
    ) -> None:
        if receipt.get("status") == "held":
            receipt["execution"] = {}
            return
        aid = nonblank_str(receipt.get("agentId"))
        extra = {"agentId": aid} if aid else {}
        if self.status == "attached":
            existing = receipt.get("execution")
            if execution is not None:
                receipt["execution"] = dict(execution)
            elif not (isinstance(existing, Mapping) and existing.get("kind") == _PASEO_AGENT_KIND):
                receipt["execution"] = {"kind": _PASEO_AGENT_KIND, **extra}
        elif self.status in {"unattached", "create_uncertain"}:
            default = {"kind": GUIDED_PIPELINE_EXECUTION_KIND, **extra}
            receipt["execution"] = dict(execution) if execution is not None else default


@dataclass(frozen=True, slots=True)
class InnerSeatLedger:
    """Sorted, deduplicated ledger of active and creation-uncertain inner Cloud seats."""

    active: tuple[str, ...] = ()
    uncertain: tuple[str, ...] = ()

    @classmethod
    def from_receipt(cls, receipt: Mapping[str, Any]) -> InnerSeatLedger:
        return cls(
            active=tuple(_clean_str_ids(receipt.get("innerSeatIds"))),
            uncertain=tuple(_clean_str_ids(receipt.get("uncertainInnerSeatIds"))),
        )

    def with_event(self, event: str, seat_id: str) -> InnerSeatLedger:
        if not seat_id or event not in (_INNER_CREATE_EVENTS | _INNER_CLEANUP_EVENTS):
            return self
        active, uncertain = set(self.active), set(self.uncertain)
        if event in {"minted", "lost", "uncertain"}:
            active.add(seat_id)
            uncertain.add(seat_id)
        elif event == "created":
            active.add(seat_id)
            uncertain.discard(seat_id)
        else:
            active.discard(seat_id)
            uncertain.discard(seat_id)
        return InnerSeatLedger(tuple(sorted(active)), tuple(sorted(uncertain)))

    def with_settled(
        self, archived_ids: Iterable[str], remaining_uncertain: Iterable[str] = ()
    ) -> InnerSeatLedger:
        cleared = {sid for sid in archived_ids if isinstance(sid, str) and sid}
        kept = {s for s in remaining_uncertain if isinstance(s, str) and s and s not in cleared}
        return InnerSeatLedger(
            active=tuple(sorted((set(self.active) - cleared) | kept)),
            uncertain=tuple(sorted((set(self.uncertain) - cleared) | kept)),
        )

    def apply_to_receipt(self, receipt: dict[str, Any]) -> None:
        receipt["innerSeatIds"] = list(self.active)
        receipt["uncertainInnerSeatIds"] = list(self.uncertain)


class _GuardOptions(TypedDict, total=False):
    expected_statuses: tuple[str, ...] | None
    allow_closing: bool
    allow_retired: bool
    allow_retire_intent: bool
    check_repair_round: bool
    require_no_process: bool
    check_process: bool
    require_guided_pipeline: bool


@dataclass(frozen=True, slots=True)
class SeatIdentityGuard:
    """Under-lock identity and occupancy predicate checked before committing a receipt transition."""

    request_id: str | None = None
    agent_id: str | None = None
    held_store_generation: int | None = None
    repair_round: int | None = None
    expected_statuses: tuple[str, ...] | None = None
    allow_closing: bool = False
    allow_retired: bool = False
    allow_retire_intent: bool = False
    require_guided_pipeline: bool = True
    require_no_process: bool = False
    expected_process: Mapping[str, Any] | None = None

    @classmethod
    def from_receipt(
        cls, receipt: Mapping[str, Any], **options: Unpack[_GuardOptions]
    ) -> SeatIdentityGuard:
        raw_gen = receipt.get("heldStoreGeneration")
        gen = raw_gen if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) else None
        check_process = options.get("check_process", False)
        raw_proc = receipt.get("pipelineProcess")
        proc = dict(raw_proc) if check_process and isinstance(raw_proc, Mapping) else None
        no_proc = options.get("require_no_process", False) or (check_process and raw_proc is None)
        return cls(
            request_id=nonblank_str(receipt.get("requestId")),
            agent_id=nonblank_str(receipt.get("agentId")),
            held_store_generation=gen,
            repair_round=int(receipt.get("repairRound") or 1)
            if options.get("check_repair_round", False)
            else None,
            expected_statuses=options.get("expected_statuses"),
            allow_closing=options.get("allow_closing", False),
            allow_retired=options.get("allow_retired", False),
            allow_retire_intent=options.get("allow_retire_intent", False),
            require_guided_pipeline=options.get("require_guided_pipeline", True),
            require_no_process=no_proc,
            expected_process=proc,
        )

    def _identity_mismatch(self, current: Mapping[str, Any]) -> str | None:
        checks = (
            (
                self.require_guided_pipeline and not is_guided_pipeline_receipt(current),
                "not_guided_pipeline",
            ),
            (
                self.request_id is not None and current.get("requestId") != self.request_id,
                "request_id_mismatch",
            ),
            (
                self.agent_id is not None and current.get("agentId") != self.agent_id,
                "agent_id_mismatch",
            ),
            (
                self.held_store_generation is not None
                and current.get("heldStoreGeneration") != self.held_store_generation,
                "generation_mismatch",
            ),
            (
                self.repair_round is not None
                and int(current.get("repairRound") or 1) != self.repair_round,
                "repair_round_mismatch",
            ),
        )
        return next((reason for failed, reason in checks if failed), None)

    def _occupancy_mismatch(self, current: Mapping[str, Any]) -> str | None:
        checks = (
            (not self.allow_closing and is_closing_receipt(current), "seat_closing"),
            (not self.allow_retired and isinstance(current.get("retiredBy"), dict), "seat_retired"),
            (
                not self.allow_retire_intent and isinstance(current.get("retireIntent"), dict),
                "retire_intent_pending",
            ),
            (
                self.expected_statuses is not None
                and str(current.get("status") or "") not in self.expected_statuses,
                "status_mismatch",
            ),
            (
                self.require_no_process and current.get("pipelineProcess") is not None,
                "process_already_published",
            ),
            (
                self.expected_process is not None
                and not _same_process_triple(current.get("pipelineProcess"), self.expected_process),
                "process_mismatch",
            ),
        )
        return next((reason for failed, reason in checks if failed), None)

    def matches(self, current: Mapping[str, Any]) -> tuple[bool, str]:
        reason = self._identity_mismatch(current) or self._occupancy_mismatch(current)
        return (False, reason) if reason is not None else (True, "")


@dataclass(frozen=True, slots=True)
class SeatTransitionResult:
    """Result of one locked ``PipelineSeatStore.transition`` attempt."""

    committed: bool
    receipt: dict[str, Any] | None
    reason: str = ""


def _read_store_receipt(receipt_path: Path) -> dict[str, Any] | None:
    from agents_remember.cli.role_launch_receipts import _read_receipt  # noqa: PLC0415

    return _read_receipt(receipt_path)


def _validate_receipt_state(receipt: Mapping[str, Any]) -> None:
    validate_seat_phase(receipt.get("status"))
    ObserverState.from_receipt(receipt)


class PipelineSeatStore:
    """Sole locked reader/writer for guided-curation-pipeline execution receipts."""

    @staticmethod
    def read_locked(receipt_path: Path) -> dict[str, Any] | None:
        with exclusive_file_lock(receipt_path, "role execution receipt"):
            return _read_store_receipt(receipt_path)

    @staticmethod
    def read_matching(receipt_path: Path, guard: SeatIdentityGuard) -> dict[str, Any] | None:
        """Read the canonical receipt under lock and return it only if ``guard`` matches."""
        with exclusive_file_lock(receipt_path, "role execution receipt"):
            current = _read_store_receipt(receipt_path)
            return current if current is not None and guard.matches(current)[0] else None

    @staticmethod
    def create_new(receipt_path: Path, payload: Mapping[str, Any]) -> bool:
        """Create an initial canonical receipt exclusively without overwriting an existing file."""
        from agents_remember.cli.role_receipt_files import (  # noqa: PLC0415
            RECEIPT_SCHEMA,
            _create_receipt,
        )

        data = dict(payload)
        if data.get("schema") != RECEIPT_SCHEMA:
            raise PipelineReceiptError("Guided-pipeline receipt requires canonical receipt schema.")
        _validate_receipt_state(data)
        return _create_receipt(receipt_path, data)

    @staticmethod
    def restore_predecessor(
        receipt_path: Path, history_path: Path, prior_receipt: Mapping[str, Any]
    ) -> bool:
        """Atomically restore an archived predecessor receipt when host archive failed."""
        from agents_remember.cli.role_receipt_files import (  # noqa: PLC0415
            RECEIPT_SCHEMA,
            _install_initial_receipt,
        )

        data = dict(prior_receipt)
        if data.get("schema") != RECEIPT_SCHEMA:
            raise PipelineReceiptError("Restored receipt requires canonical receipt schema.")
        if is_guided_pipeline_receipt(data):
            _validate_receipt_state(data)
        with exclusive_file_lock(receipt_path, "role execution receipt"):
            if not receipt_path.is_file() and history_path.is_file():
                restored = _install_initial_receipt(receipt_path, data)
                if restored:
                    with contextlib.suppress(OSError):
                        history_path.unlink()
                return restored
        return False

    @staticmethod
    def transition(
        receipt_path: Path,
        guard: SeatIdentityGuard | None,
        reducer: Callable[[dict[str, Any]], dict[str, Any] | None],
        *,
        archive_update: bool = False,
        touch_updated_at: bool = True,
    ) -> SeatTransitionResult:
        """Read, guard, reduce, validate, and atomically persist a receipt under one lock."""
        return PipelineSeatStore._commit(
            receipt_path, guard, reducer, (archive_update, None, touch_updated_at)
        )

    @staticmethod
    def advance_generation(
        receipt_path: Path,
        guard: SeatIdentityGuard | None,
        reducer: Callable[[dict[str, Any]], dict[str, Any] | None],
        *,
        prior_generation: int,
    ) -> SeatTransitionResult:
        """Commit a held-store generation increment under lock via canonical ``_write_receipt``."""
        return PipelineSeatStore._commit(
            receipt_path, guard, reducer, (False, prior_generation, True)
        )

    @staticmethod
    def _commit(
        receipt_path: Path,
        guard: SeatIdentityGuard | None,
        reducer: Callable[[dict[str, Any]], dict[str, Any] | None],
        options: tuple[bool, int | None, bool],
    ) -> SeatTransitionResult:
        from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

        archive_update, prior_gen, touch_ts = options
        with exclusive_file_lock(receipt_path, "role execution receipt"):
            current = _read_store_receipt(receipt_path)
            if current is None:
                return SeatTransitionResult(False, None, "missing")
            if guard is not None:
                ok, reason = guard.matches(current)
                if not ok:
                    return SeatTransitionResult(False, None, reason)
            updated = reducer(copy.deepcopy(current))
            if updated is None:
                return SeatTransitionResult(False, current, "aborted")
            _validate_receipt_state(updated)
            if touch_ts and updated.get("updatedAt") == current.get("updatedAt"):
                updated["updatedAt"] = now_iso()
            _write_receipt(
                receipt_path, updated, archive_update=archive_update, prior_generation=prior_gen
            )
            return SeatTransitionResult(True, updated)


def is_guided_pipeline_receipt(receipt: Mapping[str, Any] | None) -> bool:
    """Whether ``receipt`` belongs to a native guided-curation-pipeline Curator seat."""
    if not isinstance(receipt, Mapping):
        return False
    execution = receipt.get("execution")
    return receipt.get("executionKind") == GUIDED_PIPELINE_EXECUTION_KIND or (
        isinstance(execution, Mapping) and execution.get("kind") == GUIDED_PIPELINE_EXECUTION_KIND
    )


def is_closing_receipt(receipt: Mapping[str, Any]) -> bool:
    archive = receipt.get("leafArchive")
    return isinstance(archive, Mapping) and archive.get("closing") is True


def is_stranded_starting_receipt(receipt: Mapping[str, Any]) -> bool:
    """Whether a ``starting`` receipt without ``pipelineProcess`` exceeded handshake timeout."""
    if receipt.get("status") != "starting" or isinstance(receipt.get("pipelineProcess"), Mapping):
        return False
    parsed = parse_iso(
        receipt.get("startingAt") or receipt.get("createdAt") or receipt.get("updatedAt")
    )
    return (
        parsed is not None
        and (datetime.now(UTC) - parsed).total_seconds() >= _STRANDED_STARTING_SECONDS
    )


def same_live_pipeline_execution(
    current: Mapping[str, Any], expected: Mapping[str, Any], *, require_starting: bool = False
) -> bool:
    """Validate exact generation, round, process identity, and open occupancy under lock."""
    guard = SeatIdentityGuard.from_receipt(
        expected,
        expected_statuses=("starting",) if require_starting else None,
        check_repair_round=True,
        require_no_process=require_starting,
        check_process=not require_starting,
        require_guided_pipeline=False,
    )
    return guard.matches(current)[0]


def pipeline_inner_seat_ids(receipt: Mapping[str, Any]) -> list[str]:
    return list(InnerSeatLedger.from_receipt(receipt).active)


def pipeline_uncertain_seat_ids(receipt: Mapping[str, Any]) -> list[str]:
    return list(InnerSeatLedger.from_receipt(receipt).uncertain)


def record_pipeline_inner_seat_event(
    receipt_path: Path,
    event: str,
    inner_agent_id: str,
    *,
    expected_receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Persist inner seat events via ``PipelineSeatStore`` (creation closed-refused; cleanup allowed)."""
    if not inner_agent_id or event not in (_INNER_CREATE_EVENTS | _INNER_CLEANUP_EVENTS):
        return None
    clean = event in _INNER_CLEANUP_EVENTS
    if expected_receipt is not None:
        guard = SeatIdentityGuard.from_receipt(
            expected_receipt,
            check_repair_round=True,
            allow_closing=clean,
            allow_retired=clean,
            allow_retire_intent=clean,
            require_guided_pipeline=True,
        )
    else:
        guard = SeatIdentityGuard(
            allow_closing=clean,
            allow_retired=clean,
            allow_retire_intent=clean,
            require_guided_pipeline=False,
        )

    def _reduce(cur: dict[str, Any]) -> dict[str, Any]:
        InnerSeatLedger.from_receipt(cur).with_event(event, inner_agent_id).apply_to_receipt(cur)
        return cur

    res = PipelineSeatStore.transition(receipt_path, guard, _reduce)
    return res.receipt if res.committed else None


def pipeline_profile_observed_effort(
    profile: CuratorProfileSettings | CuratorPipelineProfile | None,
) -> str | None:
    """Extract explicitly configured non-blank reasoning/seat effort, else ``None``."""
    if profile is None:
        return None
    if profile.kind == "host_seat":
        return nonblank_str(profile.effort)
    if profile.kind == "openai_compatible":
        return (
            nonblank_str(profile.extra_body.get("reasoning_effort"))
            if isinstance(profile.extra_body, Mapping)
            else None
        )
    return None


def _update_observed_choice(
    choices: dict[str, Any], key: str, default_entry: dict[str, Any] | None, observed: str | None
) -> None:
    raw = choices.get(key)
    if observed is not None:
        entry = dict(raw) if isinstance(raw, Mapping) else dict(default_entry or {})
        entry["observedValue"] = observed
        choices[key] = entry
    elif isinstance(raw, Mapping):
        entry = dict(raw)
        entry.pop("observedValue", None)
        choices[key] = entry
    elif default_entry is not None:
        choices[key] = dict(default_entry)


def apply_observed_pipeline_choices(receipt: dict[str, Any]) -> None:
    """Stamp truthful ``choices.*.observedValue`` fields onto a running guided-pipeline receipt."""
    raw_spec, raw_ch = receipt.get("pipelineLaunchSpec"), receipt.get("choices")
    spec: Mapping[str, Any] = raw_spec if isinstance(raw_spec, Mapping) else {}
    choices: dict[str, Any] = dict(raw_ch) if isinstance(raw_ch, Mapping) else {}
    src = "our settings"
    agent_def = {"value": CURATOR_PIPELINE_HARNESS, "source": src}
    model_def = {"value": receipt.get("pipelineProfile"), "source": src}
    obs_eff = nonblank_str(spec.get("profileEffort"))
    eff_def = {"value": None, "source": "not applicable"} if obs_eff else None
    _update_observed_choice(choices, "agent", agent_def, CURATOR_PIPELINE_HARNESS)
    _update_observed_choice(choices, "model", model_def, nonblank_str(spec.get("profileModel")))
    _update_observed_choice(choices, "effort", eff_def, obs_eff)
    receipt["choices"] = choices
