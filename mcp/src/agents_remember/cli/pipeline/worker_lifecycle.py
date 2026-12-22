"""Guided curation pipeline inner-seat settlement, unified teardown, and reconciliation.

Enforces strict teardown ordering (side-effect-free refusal -> hold -> stop -> inner seats ->
replacement lease -> outer observer -> retirement commit) while carrying one immutable
admitted-seat identity guard across every reread and mutating receipts via ``PipelineSeatStore``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NoReturn, Protocol

from fastapi import HTTPException

from agents_remember.application.curation_pipeline.lease import acquire_curation_writer_lease
from agents_remember.cli.pipeline.delivery_ledger import (
    FailureIntentSpec,
    attach_terminal_failure_intents,
    suppress_pending_deliveries_for_replacement,
)
from agents_remember.cli.pipeline.observer_journal import mark_observer_binding_closed
from agents_remember.cli.pipeline.observer_settlement import (
    OuterObserverSettleResult,
    settle_outer_observer_seat,
)
from agents_remember.cli.pipeline.process_control import (
    check_process_liveness,
    pipeline_process_liveness,
    stop_pipeline_process,
)
from agents_remember.cli.pipeline.seat_store import (
    InnerSeatLedger,
    PipelineSeatStore,
    SeatIdentityGuard,
    is_closing_receipt,
    is_stranded_starting_receipt,
    now_iso,
    pipeline_inner_seat_ids,
    pipeline_uncertain_seat_ids,
)
from agents_remember.cli.role_activity import unpublish_receipt_role_agent
from agents_remember.cli.role_retirement_receipt import (
    Retirement,
    clear_retirement,
    hold_retirement,
    settle_retirement,
)
from agents_remember.errors import HostCallFailure
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import SeatArchiveReply, host_port

if TYPE_CHECKING:
    from agents_remember.cli.paseo_launch import StartingAgent

TeardownReason = Literal["retire", "replace", "leaf_archive"]


class InnerSeatArchiveHost(Protocol):
    def archive_seat(self, config: McpRuntimeConfig, agent_id: str) -> SeatArchiveReply: ...


class ReplacementRequest(Protocol):
    @property
    def started_by(self) -> StartingAgent | None: ...
    @property
    def replaces_agent_id(self) -> str | None: ...
    @property
    def interrupt_turn(self) -> bool: ...
    @property
    def request_id(self) -> str | None: ...


@dataclass(frozen=True, slots=True)
class InnerSeatArchiveResult:
    archived: tuple[str, ...]
    gone: tuple[str, ...]
    owed: tuple[dict[str, str], ...]
    host_calls: int


@dataclass(frozen=True, slots=True)
class PipelineTeardownOptions:
    reason: TeardownReason
    interrupt_turn: bool = False
    host: InnerSeatArchiveHost | None = None
    replacement: ReplacementRequest | Retirement | None = None
    intent: Retirement | None = None


@dataclass(frozen=True, slots=True)
class PipelineTeardownResult:
    ok: bool
    status: str
    reason: str = ""
    receipt: dict[str, Any] | None = None
    inner_result: InnerSeatArchiveResult | None = None
    observer_result: OuterObserverSettleResult | None = None
    held_cleared: bool = False
    detail: str = ""


class _TeardownStop(Exception):
    def __init__(self, result: PipelineTeardownResult) -> None:
        super().__init__(result.detail)
        self.result = result


@dataclass(slots=True)
class _TeardownCtx:
    config: McpRuntimeConfig
    path: Path
    guard: SeatIdentityGuard
    options: PipelineTeardownOptions
    intent: Retirement | None
    inner: InnerSeatArchiveResult | None = None
    outer: OuterObserverSettleResult | None = None

    def ok(self, status: str, detail: str, receipt: dict[str, Any]) -> PipelineTeardownResult:
        return PipelineTeardownResult(
            True, status, self.options.reason, receipt, self.inner, self.outer, False, detail
        )

    def halt(
        self,
        status: str,
        detail: str,
        receipt: dict[str, Any] | None = None,
        *,
        cleared: bool = False,
    ) -> NoReturn:
        res = PipelineTeardownResult(
            False, status, self.options.reason, receipt, self.inner, self.outer, cleared, detail
        )
        raise _TeardownStop(res)

    def reread(self, phase: str) -> dict[str, Any]:
        live = PipelineSeatStore.read_matching(self.path, self.guard)
        if live is None:
            self.halt("receipt-changed", f"The pipeline seat receipt changed {phase}.")
        return live


def _admitted_guard(receipt: Mapping[str, Any]) -> SeatIdentityGuard:
    return SeatIdentityGuard.from_receipt(
        receipt,
        allow_closing=True,
        allow_retired=True,
        allow_retire_intent=True,
        check_repair_round=True,
    )


def settle_pipeline_inner_seats(
    config: McpRuntimeConfig,
    receipt_path: Path,
    *,
    host: InnerSeatArchiveHost | None = None,
    expected_receipt: Mapping[str, Any] | None = None,
) -> InnerSeatArchiveResult:
    """Archive every remaining inner host seat on ``receipt_path``, keeping uncertain debt owed."""
    guard = _admitted_guard(expected_receipt) if expected_receipt is not None else None
    current = (
        PipelineSeatStore.read_matching(receipt_path, guard)
        if guard is not None
        else PipelineSeatStore.read_locked(receipt_path)
    )
    if current is None or not (seats := pipeline_inner_seat_ids(current)):
        return InnerSeatArchiveResult((), (), (), 0)
    guard = guard or _admitted_guard(current)
    uncertain = set(pipeline_uncertain_seat_ids(current))
    bound_host: InnerSeatArchiveHost = host if host is not None else host_port()
    archived, gone, owed, cleared = [], [], [], set()
    for seat_id in seats:
        try:
            reply = bound_host.archive_seat(config, seat_id)
        except HostCallFailure as error:
            owed.append({"agentId": seat_id, "reason": str(error)})
            continue
        if reply.archived is True:
            archived.append(seat_id)
            cleared.add(seat_id)
        elif reply.found is False and seat_id not in uncertain:
            gone.append(seat_id)
            cleared.add(seat_id)
        else:
            why = (
                "The inner host seat creation was unresolved; host absence does not clear owed archival debt until creation settles."
                if reply.found is False
                else "The host did not confirm archival."
            )
            owed.append({"agentId": seat_id, "reason": why})
    if cleared:
        rem = tuple(item["agentId"] for item in owed if item["agentId"] in uncertain)

        def _clear(latest: dict[str, Any]) -> dict[str, Any]:
            InnerSeatLedger.from_receipt(latest).with_settled(cleared, rem).apply_to_receipt(latest)
            return latest

        PipelineSeatStore.transition(receipt_path, guard, _clear, archive_update=True)
    return InnerSeatArchiveResult(tuple(archived), tuple(gone), tuple(owed), len(seats))


def _forget_recovery_for(
    config: McpRuntimeConfig, receipt_path: Path, receipt: Mapping[str, Any]
) -> None:
    from agents_remember.cli.pipeline.recovery_index import (  # noqa: PLC0415
        forget_pipeline_recovery_path,
        recovery_generation_key,
    )

    forget_pipeline_recovery_path(
        config.coordination_root, receipt_path, expected_generation=recovery_generation_key(receipt)
    )


def _resolve_teardown_intent(options: PipelineTeardownOptions) -> Retirement | None:
    if options.intent is not None or options.reason == "leaf_archive":
        return options.intent
    if isinstance(options.replacement, Retirement):
        return options.replacement
    if options.reason == "replace":
        repl = options.replacement
        req_id = repl.request_id if repl is not None else None
        caller_id = repl.started_by.agent_id if (repl is not None and repl.started_by) else None
        caller = f"agent {caller_id}" if caller_id else "the launcher"
        why = f"replaced by a new start{f' (request {req_id})' if req_id else ''} authorized by {caller}"
        return Retirement(caller, caller_id, why, f"Replaced by {caller}: {why}.", req_id)
    return Retirement("pipeline-retire", None, "retired", "Retired guided-pipeline Curator seat.")


def _clear_teardown_hold(
    receipt_path: Path, working: dict[str, Any], intent: Retirement | None
) -> tuple[dict[str, Any], bool]:
    if intent is None:
        return working, False
    try:
        cleared = clear_retirement(receipt_path, working, intent)
    except OSError:
        return working, False
    return cleared.receipt, cleared.state == "cleared"


def _liveness_refusal(
    liveness: str, holder: str, reason: TeardownReason, interrupt_turn: bool
) -> tuple[str, str] | None:
    if liveness == "alive" and not interrupt_turn and reason in {"retire", "replace"}:
        flag = "replaces_interrupt_turn=True" if reason == "replace" else "interrupt_turn=True"
        verb = "stop and replace" if reason == "replace" else "stop and retire"
        return (
            "agent-in-turn",
            f"Guided-pipeline Curator agent {holder} is still running; pass {flag} to {verb} it.",
        )
    if liveness == "unknown":
        return (
            "stop-failed",
            f"Process liveness for guided-pipeline Curator agent {holder} is unreadable; retry once process state can be verified.",
        )
    return None


def _preflight_retire_or_replace(ctx: _TeardownCtx, live: dict[str, Any]) -> None:
    """Side-effect-free refusal check before writing any ``retireIntent`` hold."""
    assert ctx.intent is not None
    holder = str(live.get("agentId") or "")
    if isinstance(live.get("retiredBy"), dict):
        return
    if (pending := live.get("retireIntent")) is not None:
        if not isinstance(pending, dict) or any(
            pending.get(k) != v for k, v in ctx.intent.fields().items()
        ):
            ctx.halt("pending-conflict", f"Agent {holder} has an unfinished retirement.", live)
        return
    if refusal := _liveness_refusal(
        pipeline_process_liveness(live), holder, ctx.options.reason, ctx.options.interrupt_turn
    ):
        ctx.halt(refusal[0], refusal[1], live)


def _hold_for_teardown(ctx: _TeardownCtx, live: dict[str, Any]) -> dict[str, Any]:
    from agents_remember.cli.role_launch_receipts import _archive_receipt  # noqa: PLC0415

    assert ctx.intent is not None
    hold_guard = replace(ctx.guard, allow_retired=False, allow_retire_intent=False)

    def _before_hold(cur: dict[str, Any]) -> tuple[str, str] | None:
        return _liveness_refusal(
            pipeline_process_liveness(cur),
            str(cur.get("agentId") or ""),
            ctx.options.reason,
            ctx.options.interrupt_turn,
        )

    try:
        held = hold_retirement(
            ctx.path, live, ctx.intent, guided_guard=hold_guard, before_hold=_before_hold
        )
    except OSError as err:
        ctx.halt("retire-record-failed", f"Could not save the retirement before stop: {err}", live)
    if not ctx.guard.matches(held.receipt)[0]:
        ctx.halt("receipt-changed", f"The retirement receipt changed ({held.state}).")
    if held.state == "refused":
        ctx.halt(held.refusal_status or "agent-in-turn", held.refusal_detail, held.receipt)
    if held.state == "already-retired":
        holder = str(held.receipt.get("agentId") or "")
        unpublish_receipt_role_agent(ctx.config, holder)
        if ctx.options.reason == "replace":
            _archive_receipt(ctx.path, held.receipt)
        _forget_recovery_for(ctx.config, ctx.path, held.receipt)
        msg = f"Agent {holder} was already retired."
        raise _TeardownStop(ctx.ok("already-retired", msg, held.receipt))
    if held.state != "held":
        msg = (
            f"Agent {held.receipt.get('agentId')} has an unfinished retirement."
            if held.state == "pending-conflict"
            else f"The retirement receipt changed ({held.state})."
        )
        ctx.halt(held.state, msg, held.receipt)
    return held.receipt


def _mark_stranded_abandoned(ctx: _TeardownCtx) -> dict[str, Any] | None:
    guard = replace(ctx.guard, expected_statuses=("starting",), require_no_process=True)

    def _reduce(latest: dict[str, Any]) -> dict[str, Any] | None:
        if not is_stranded_starting_receipt(latest):
            return None
        now = now_iso()
        latest.update(
            status="failed",
            stopReason="spawn_abandoned",
            detail="Guided curation pipeline never published process identity after starting.",
            updatedAt=now,
            terminalObservedAt=now,
        )
        return latest

    res = PipelineSeatStore.transition(
        ctx.path, guard, _reduce, archive_update=True, touch_updated_at=False
    )
    return res.receipt if (res.committed or res.reason == "aborted") else None


def _stop_worker_for_teardown(ctx: _TeardownCtx, working: dict[str, Any]) -> dict[str, Any]:
    holder = str(working.get("agentId") or "")
    if ctx.options.reason == "leaf_archive" and is_stranded_starting_receipt(working):
        updated = _mark_stranded_abandoned(ctx)
        return updated if updated is not None else ctx.reread("while settling a stranded start")
    liveness = pipeline_process_liveness(working)
    refusal = _liveness_refusal(liveness, holder, ctx.options.reason, ctx.options.interrupt_turn)
    if (
        refusal is None
        and liveness == "alive"
        and stop_pipeline_process(working.get("pipelineProcess")) != "exited"
    ):
        refusal = (
            "stop-failed",
            f"Could not confirm exit of guided-pipeline Curator agent {holder}; nothing was archived.",
        )
    if refusal is not None:
        after_clear, cleared = _clear_teardown_hold(ctx.path, working, ctx.intent)
        ctx.halt(refusal[0], refusal[1], after_clear, cleared=cleared)
    return ctx.reread("during worker stop")


def _require_replace_writer_lease(ctx: _TeardownCtx, working: dict[str, Any]) -> None:
    memory_root = (working.get("workspace") or {}).get("memoryRoot")
    if isinstance(memory_root, str) and memory_root:
        lease = acquire_curation_writer_lease(ctx.config.coordination_root, Path(memory_root))
        if lease is None:
            holder = str(working.get("agentId") or "")
            after_clear, cleared = _clear_teardown_hold(ctx.path, working, ctx.intent)
            msg = f"Cannot replace guided-pipeline Curator {holder} while the leaf memory writer lease is held."
            ctx.halt("lease-held", msg, after_clear, cleared=cleared)
        lease.close()


def _prepare_replace_teardown(ctx: _TeardownCtx, working: dict[str, Any]) -> dict[str, Any]:
    assert ctx.intent is not None
    _require_replace_writer_lease(ctx, working)

    def _stamp_auth(latest: dict[str, Any]) -> dict[str, Any] | None:
        pending = latest.get("retireIntent")
        if "replaceAuthorizedAt" in latest or not isinstance(pending, Mapping):
            return None
        latest["replaceAuthorizedBy"] = ctx.intent.caller
        latest["replaceAuthorizedAt"] = pending.get("at") or now_iso()
        return latest

    res = PipelineSeatStore.transition(ctx.path, ctx.guard, _stamp_auth)
    if not res.committed and res.reason != "aborted":
        ctx.halt("receipt-changed", "The pipeline seat receipt changed before replacement commit.")
    return res.receipt or working


def _finalize_replacement_receipt(ctx: _TeardownCtx, working: dict[str, Any]) -> dict[str, Any]:
    from agents_remember.cli.role_launch_receipts import _archive_receipt  # noqa: PLC0415

    def _suppress(latest: dict[str, Any]) -> dict[str, Any]:
        suppress_pending_deliveries_for_replacement(latest)
        return latest

    res = PipelineSeatStore.transition(ctx.path, ctx.guard, _suppress)
    updated = res.receipt or working
    if (not res.committed and res.reason != "aborted") or not ctx.guard.matches(updated)[0]:
        ctx.halt("receipt-changed", "The pipeline seat receipt changed before replacement archive.")
    unpublish_receipt_role_agent(ctx.config, str(updated.get("agentId") or ""))
    _archive_receipt(ctx.path, updated)
    _forget_recovery_for(ctx.config, ctx.path, updated)
    return updated


def _commit_settled_teardown(ctx: _TeardownCtx, working: dict[str, Any]) -> PipelineTeardownResult:
    holder = str(working.get("agentId") or "")
    if ctx.options.reason == "leaf_archive":
        mark_observer_binding_closed(working)
        msg = "Guided curation pipeline process exited and seats settled."
        return ctx.ok("settled", msg, working)
    assert ctx.intent is not None
    if ctx.options.reason == "replace":
        working = _prepare_replace_teardown(ctx, working)
    latest = ctx.reread("before retirement settlement")
    mark_observer_binding_closed(latest)
    try:
        settled = settle_retirement(ctx.path, latest, ctx.intent)
    except (OSError, ValueError) as error:
        ctx.halt("retire-record-failed", f"The retirement could not be recorded: {error}", latest)
    if not ctx.guard.matches(settled.receipt)[0]:
        ctx.halt("receipt-changed", "Receipt changed during retirement settlement.")
    if settled.state not in {"recorded", "already-retired"}:
        status = settled.state if ctx.options.reason == "replace" else "retire-record-failed"
        ctx.halt(status, f"The retirement receipt changed ({settled.state}).", settled.receipt)
    if ctx.options.reason == "replace":
        final = _finalize_replacement_receipt(ctx, settled.receipt)
        return ctx.ok("replaced", f"Replaced guided-pipeline Curator agent {holder}.", final)
    unpublish_receipt_role_agent(ctx.config, holder)
    _forget_recovery_for(ctx.config, ctx.path, settled.receipt)
    status = "already-retired" if settled.state == "already-retired" else "retired"
    msg = f"Agent {holder} was retired by {ctx.intent.caller}. The receipt names the reason."
    return ctx.ok(status, msg, settled.receipt)


def teardown_pipeline_seat(
    config: McpRuntimeConfig,
    receipt_path: Path,
    current: Mapping[str, Any],
    options: PipelineTeardownOptions,
) -> PipelineTeardownResult:
    """Idempotently tear down a pipeline seat in strict identity-guarded order."""
    ctx = _TeardownCtx(
        config, receipt_path, _admitted_guard(current), options, _resolve_teardown_intent(options)
    )
    try:
        working = ctx.reread("before teardown")
        if options.reason in {"retire", "replace"}:
            _preflight_retire_or_replace(ctx, working)
            working = _hold_for_teardown(ctx, working)
        working = _stop_worker_for_teardown(ctx, working)
        ctx.inner = settle_pipeline_inner_seats(
            config, receipt_path, host=options.host, expected_receipt=working
        )
        working = ctx.reread("during inner seat settlement")
        if ctx.inner.owed:
            desc = "; ".join(f"{item['agentId']}: {item['reason']}" for item in ctx.inner.owed)
            ctx.halt(
                "inner-seats-owed", f"Inner Cloud seats remain owed archival ({desc}).", working
            )
        if options.reason == "replace":
            _require_replace_writer_lease(ctx, working)
        outer_kw = {"close_binding": False} if options.reason == "replace" else {}
        ctx.outer = settle_outer_observer_seat(config, receipt_path, working, **outer_kw)
        working = ctx.reread("during outer observer settlement")
        if not ctx.outer.settled:
            fallback = (
                f"Foreground Curator observer {working.get('agentId')} remains owed archival."
            )
            ctx.halt("outer-observer-owed", ctx.outer.reason or fallback, working)
        return _commit_settled_teardown(ctx, working)
    except _TeardownStop as stopped:
        return stopped.result


def _mark_pipeline_failure(
    cur: dict[str, Any], stop_reason: str, last_stage: str, detail: str, inner_archived: bool
) -> dict[str, Any]:
    now = now_iso()
    cur.update(
        status="failed",
        stopReason=stop_reason,
        detail=detail,
        updatedAt=now,
        terminalObservedAt=now,
        pipelineOutcome={
            "status": "failed",
            "stopReason": stop_reason,
            "detail": detail,
            "computationOk": False,
            "evidenceFlushed": False,
            "innerSeatsArchived": inner_archived,
            "handoffDelivered": False,
            "pendingDelivery": None,
        },
    )
    attach_terminal_failure_intents(
        cur, FailureIntentSpec(stop_reason, stop_reason, last_stage, detail)
    )
    return cur


def reconcile_running_pipeline_receipt(path: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    """Settle confirmed-dead ``running`` or stranded ``starting`` pipeline receipts via store."""
    status = receipt.get("status")
    if status == "starting" and is_stranded_starting_receipt(receipt):
        guard = SeatIdentityGuard.from_receipt(
            receipt,
            expected_statuses=("starting",),
            check_repair_round=True,
            require_no_process=True,
        )

        def _reduce(cur: dict[str, Any]) -> dict[str, Any] | None:
            if not is_stranded_starting_receipt(cur):
                return None
            detail = (
                "Parent died or abandoned launch before publishing detached process identity; "
                f"child aborted before Stage 0. Replace with replacesAgentId={cur.get('agentId')}."
            )
            return _mark_pipeline_failure(cur, "spawn_abandoned", "spawn", detail, True)
    elif status == "running" and check_process_liveness(receipt.get("pipelineProcess")) == "dead":
        guard = SeatIdentityGuard.from_receipt(
            receipt, expected_statuses=("running",), check_repair_round=True, check_process=True
        )

        def _reduce(cur: dict[str, Any]) -> dict[str, Any] | None:
            if check_process_liveness(cur.get("pipelineProcess")) != "dead":
                return None
            log = cur.get("runnerStderrLog")
            note = f" Inspect crash log: {log}" if isinstance(log, str) and log else ""
            base = cur.get("baselineMemoryTree")
            rec_note = (
                f" Baseline memory tree at start: {base[:12]}. Inspect or restore dirty memory "
                f"edits via worktree_status before replacing with replacesAgentId={cur.get('agentId') or ''}."
                if isinstance(base, str) and base
                else ""
            )
            detail = f"The guided curation pipeline process exited before publishing its final outcome.{note}{rec_note}"
            return _mark_pipeline_failure(
                cur,
                "process_exited_unexpectedly",
                "running",
                detail,
                not pipeline_inner_seat_ids(cur),
            )
    else:
        return receipt
    return (
        PipelineSeatStore.transition(path, guard, _reduce, touch_updated_at=False).receipt
        or receipt
    )


def _validate_pipeline_replacement_request(
    current: Mapping[str, Any], holder: str, status: str, replaces_agent_id: str | None
) -> None:
    if status == "starting":
        msg = f"A guided-pipeline launch of this leaf seat is still starting (request {current.get('requestId')}); nothing was started or archived."
    elif replaces_agent_id is None:
        owner = current.get("parentAgentId")
        started = f"agent {owner}" if isinstance(owner, str) and owner else "the launcher"
        msg = (
            f"This leaf Curator seat is held by guided-pipeline agent {holder} (status {status!r}, started by {started}). "
            "Terminal and active pipeline seats hold occupancy until retired or explicitly replaced with replacesAgentId."
        )
    elif replaces_agent_id != holder:
        msg = f"Agent {replaces_agent_id} holds no seat of this leaf selection; its holder is agent {holder}. Nothing was archived."
    else:
        return
    raise HTTPException(status_code=409, detail=msg)


def reconcile_pipeline_leaf_occupancy(
    config: McpRuntimeConfig, path: Path, current: dict[str, Any], replacement: ReplacementRequest
) -> None:
    """Enforce leaf occupancy & explicit replacement for guided-pipeline Curator seats."""
    from agents_remember.cli.role_launch_liveness import (  # noqa: PLC0415
        _pending_retirement,
        _Replacement,
        _replacement_caller,
        _replacement_intent,
    )
    from agents_remember.cli.role_launch_receipts import _archive_receipt  # noqa: PLC0415

    retired_or_rejected = (
        isinstance(current.get("retiredBy"), dict) or str(current.get("status")) == "rejected"
    )
    if retired_or_rejected or is_closing_receipt(current):
        if retired_or_rejected:
            unpublish_receipt_role_agent(config, str(current.get("agentId") or ""))
        _archive_receipt(path, current)
        _forget_recovery_for(config, path, current)
        return
    if str(current.get("status")) in {"starting", "running"}:
        current = reconcile_running_pipeline_receipt(path, current)
    holder, status = str(current.get("agentId") or ""), str(current.get("status") or "")
    _validate_pipeline_replacement_request(current, holder, status, replacement.replaces_agent_id)
    repl = (
        replacement
        if isinstance(replacement, _Replacement)
        else _Replacement(
            replacement.started_by,
            replacement.replaces_agent_id,
            replacement.interrupt_turn,
            replacement.request_id,
            bool(getattr(replacement, "step_up", False)),
        )
    )
    caller = _replacement_caller(config, current, holder, repl)
    opts = PipelineTeardownOptions(
        "replace", repl.interrupt_turn, replacement=repl, intent=_replacement_intent(caller, repl)
    )
    result = teardown_pipeline_seat(config, path, current, opts)
    if result.ok:
        return
    if result.status == "pending-conflict":
        raise _pending_retirement(result.receipt or current)
    detail = (
        "The predecessor receipt changed. Start again."
        if result.status == "receipt-changed"
        else result.detail
    )
    raise HTTPException(status_code=409, detail=detail)


__all__ = [
    "InnerSeatArchiveHost",
    "InnerSeatArchiveResult",
    "PipelineTeardownOptions",
    "PipelineTeardownResult",
    "ReplacementRequest",
    "TeardownReason",
    "reconcile_pipeline_leaf_occupancy",
    "reconcile_running_pipeline_receipt",
    "settle_pipeline_inner_seats",
    "teardown_pipeline_seat",
]
