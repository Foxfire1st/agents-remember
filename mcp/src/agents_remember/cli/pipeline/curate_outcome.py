"""Terminal outcome construction, report rendering, receipt commit, and delivery for curation runs.

Handles cumulative Markdown summary rendering (via ``kernel.atomic_write.atomic_write_text``),
terminal receipt commits strictly through ``PipelineSeatStore.transition``, journal terminal
emission, and post-commit delivery intent draining.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from fastapi import HTTPException

from agents_remember.application.curation_pipeline.lease import (
    TerminationRequested,
    defer_sigterm_during_commit,
)
from agents_remember.application.curation_pipeline.orchestrator import CurationRunResult
from agents_remember.cli.pipeline.delivery_handoff import deliver_candidate_to_reviewer
from agents_remember.cli.pipeline.delivery_intents import drain_pipeline_delivery_intents
from agents_remember.cli.pipeline.delivery_ledger import (
    FailureIntentSpec,
    attach_candidate_handoff_intent,
    attach_terminal_failure_intents,
)
from agents_remember.cli.pipeline.observer_journal import emit_journal_event_for_receipt
from agents_remember.cli.pipeline.seat_store import (
    PipelineSeatStore,
    now_iso,
    pipeline_inner_seat_ids,
    same_live_pipeline_execution,
)
from agents_remember.kernel.atomic_write import atomic_write_text
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.worktrees.modules.git import worktree_candidate_tree
from agents_remember.worktrees.role_reports import collect_execution_reports


@dataclass(frozen=True, slots=True)
class _CommitTarget:
    receipt_path: Path
    receipt: Mapping[str, Any]
    runtime: McpRuntimeConfig | None
    report_path: Path
    round_dir: Path


def _read_receipt_safe(receipt_path: Path) -> dict[str, Any] | None:
    try:
        return PipelineSeatStore.read_locked(receipt_path)
    except (OSError, ValueError, HTTPException):
        return None


def _capture_tree(root: Path | None) -> str:
    if root is None or not root.is_dir():
        return "unreadable"
    try:
        with TemporaryDirectory(prefix="ar-curate-tree-") as tmp:
            return worktree_candidate_tree(root, Path(tmp) / "index")
    except Exception:
        return "unreadable"


def _optional_report_sections(
    receipt: Mapping[str, Any], outcome: Mapping[str, Any]
) -> list[tuple[str, list[str]]]:
    sections: list[tuple[str, list[str]]] = []
    if (receipt.get("intakeMode") or "unknown") == "standalone-dashboard":
        sections.append(
            (
                "Intake Disclosure",
                [
                    "Standalone Dashboard launch on a leaf with no Reviewer seat. Code review "
                    "PASS evidence was not Reviewer-checked before this curation run."
                ],
            )
        )
    ev = receipt.get("intakeEvidence")
    if isinstance(ev, Mapping) and ev.get("verdictRef"):
        sections.append(
            (
                "Checked Reviewer Intake",
                [
                    f"- Code round: `{ev.get('round')}`",
                    f"- Verdict ref: `{ev.get('verdictRef')}`",
                    f"- Verified candidateIdentity: `{ev.get('candidateIdentity')}`",
                ],
            )
        )
    pending = outcome.get("pendingDelivery")
    if isinstance(pending, Mapping):
        body = [
            f"- State: `{pending.get('state')}`",
            f"- Recipient role: `{pending.get('recipientRole')}`",
            f"- Reason: {pending.get('reason')}",
        ]
        if pending.get("heldMessageId"):
            body.append(f"- Held message ID: `{pending['heldMessageId']}`")
        if pending.get("reportingManagerAgentId"):
            body.append(
                f"- Live Manager reporting recipient: `{pending['reportingManagerAgentId']}`"
            )
        sections.append(("Pending Delivery", body))
    if detail := str(outcome.get("detail") or "").strip():
        sections.append(("Detail", [detail]))
    prior = receipt.get("roundHistory")
    if isinstance(prior, list) and prior:
        sections.append(
            (
                "Prior Rounds",
                [
                    f"- Round `{e.get('round')}`: status=`{e.get('status')}` "
                    f"stopReason=`{e.get('stopReason')}` memoryTree=`{e.get('memoryTree')}` "
                    f"scratch=`{e.get('roundDir')}`"
                    for e in prior
                    if isinstance(e, Mapping)
                ],
            )
        )
    return sections


def _render_cumulative_report(
    receipt: Mapping[str, Any], outcome: Mapping[str, Any], round_dir: Path
) -> str:
    spec = receipt.get("pipelineLaunchSpec") or {}
    profile = receipt.get("pipelineProfile") or spec.get("profileName") or "unknown"
    stderr_log = (
        receipt.get("runnerStderrLog") or (round_dir.parent / "runner.stderr.log").as_posix()
    )
    lines = [
        f"# Guided Curation Summary — {spec.get('leafId') or 'unknown'}",
        "",
        f"- **Request ID:** `{receipt.get('requestId')}`",
        f"- **Agent ID:** `{receipt.get('agentId')}`",
        f"- **Profile:** `{profile}`",
        f"- **Intake Mode:** `{receipt.get('intakeMode') or 'unknown'}`",
        f"- **Round:** `{int(receipt.get('repairRound') or 1)}`",
        f"- **Status:** `{outcome.get('status')}`",
        f"- **Stop Reason:** `{outcome.get('stopReason')}`",
        f"- **Code Tree:** `{outcome.get('codeTree')}`",
        f"- **Memory Tree:** `{outcome.get('memoryTree')}`",
    ]
    ckpt = outcome.get("checkpointPath")
    all_sections = [
        (
            "Status Dimensions",
            [
                f"- `{k}`: `{outcome.get(k)}`"
                for k in (
                    "computationOk",
                    "evidenceFlushed",
                    "innerSeatsArchived",
                    "handoffDelivered",
                )
            ],
        ),
        *_optional_report_sections(receipt, outcome),
        (
            "Round Artifacts",
            [
                f"- Scratch round directory: `{round_dir.as_posix()}`",
                f"- Runner stderr log: `{stderr_log}`",
                f"- Provenance: `{(round_dir / 'run_provenance.json').as_posix()}`",
                f"- Call log: `{(round_dir / 'llm_calls.jsonl').as_posix()}`",
                f"- Handoff JSON: `{(round_dir / 'handoff.json').as_posix()}`",
                *([f"- Post-MQC checkpoint: `{ckpt}`"] if isinstance(ckpt, str) and ckpt else []),
                "",
            ],
        ),
    ]
    for title, body in all_sections:
        lines.extend(["", f"## {title}", "", *body])
    return "\n".join(lines)


def _try_write_report(
    report_path: Path, receipt: Mapping[str, Any], outcome: Mapping[str, Any], round_dir: Path
) -> str | None:
    try:
        atomic_write_text(report_path, _render_cumulative_report(receipt, outcome, round_dir))
    except OSError as error:
        return str(error)
    return None


def _attach_terminal_outcome_intents(
    current: dict[str, Any], outcome: Mapping[str, Any], report_path: Path
) -> None:
    if outcome["status"] == "completed":
        attach_candidate_handoff_intent(
            current,
            code_tree=str(outcome.get("codeTree") or ""),
            memory_tree=str(outcome.get("memoryTree") or ""),
            report_path=report_path.as_posix(),
        )
    elif outcome.get("stopReason") == "authority_mismatch":
        current["supervisorReconcilePending"] = True
    else:
        stop = str(outcome.get("stopReason") or "failed")
        raw_rr = outcome.get("reviewRound")
        rev_round = raw_rr if isinstance(raw_rr, int) and not isinstance(raw_rr, bool) else None
        attach_terminal_failure_intents(
            current,
            FailureIntentSpec(
                stop_reason=stop,
                internal_reason=str(outcome.get("internalReason") or stop),
                last_stage=str(outcome.get("lastStage") or ""),
                detail=str(outcome.get("detail") or ""),
                report_path=report_path.as_posix(),
                review_round=rev_round,
                surviving_work=str(outcome.get("survivingWork") or ""),
            ),
        )


def _commit_terminal_receipt(
    receipt_path: Path,
    expected_receipt: Mapping[str, Any],
    outcome: dict[str, Any],
    report_path: Path,
) -> dict[str, Any] | None:
    def _reduce(cur: dict[str, Any]) -> dict[str, Any] | None:
        if not same_live_pipeline_execution(cur, expected_receipt):
            return None
        prev, rnd = cur.get("pipelineOutcome"), int(cur.get("repairRound") or 1)
        if isinstance(prev, Mapping) and prev.get("memoryTree") and rnd > 1:
            hist = list(cur.get("roundHistory") or ())
            if not any(
                isinstance(h, Mapping) and h.get("memoryTree") == prev.get("memoryTree")
                for h in hist
            ):
                hist.append(
                    {
                        "round": rnd - 1,
                        "status": prev.get("status"),
                        "stopReason": prev.get("stopReason"),
                        "memoryTree": prev.get("memoryTree"),
                        "roundDir": prev.get("roundDir") or "",
                    }
                )
                cur["roundHistory"] = hist
        now, rep_str = now_iso(), report_path.as_posix()
        cur.update(
            status=outcome["status"],
            stopReason=outcome["stopReason"],
            detail=outcome["detail"],
            pipelineOutcome=dict(outcome),
            updatedAt=now,
            terminalObservedAt=now,
            result={
                "summary": (
                    f"Guided curation {outcome['status']} ({outcome['stopReason']}); "
                    f"memoryTree={outcome.get('memoryTree')}"
                )
            },
            report={"path": rep_str, "canonicalPath": rep_str},
        )
        if outcome.get("pendingDelivery") is not None:
            cur["pendingDelivery"] = outcome["pendingDelivery"]
        else:
            cur.pop("pendingDelivery", None)
        try:
            cur["reportCollection"] = collect_execution_reports(cur)
        except Exception as err:
            cur["reportCollection"] = {
                "state": "failed",
                "detail": str(err),
                "sourcesPreserved": True,
            }
        _attach_terminal_outcome_intents(cur, outcome, report_path)
        return cur

    res = PipelineSeatStore.transition(receipt_path, None, _reduce, touch_updated_at=False)
    return res.receipt if res.committed else None


def _outcome_review_round(
    phases: Mapping[str, Any], latest: Mapping[str, Any] | None
) -> int | None:
    rev_ctx = phases.get("review_context")
    raw = rev_ctx.get("reviewRound") if isinstance(rev_ctx, Mapping) else None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    handled = latest.get("repairTriggersHandled") if latest is not None else None
    if isinstance(handled, list) and handled and isinstance(handled[-1], Mapping):
        raw_r = handled[-1].get("reviewRound")
        if isinstance(raw_r, int) and not isinstance(raw_r, bool):
            return raw_r
    return None


def _str_paths(raw: Any) -> list[str]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    return [s for item in raw if isinstance(item, str) and (s := item.strip())]


def _outcome_surviving_work(phases: Mapping[str, Any], *, overall_ok: bool) -> str:
    if overall_ok:
        return ""
    pub = phases.get("publication")
    if not isinstance(pub, Mapping):
        return ""
    delta = pub.get("promotedDelta")
    delta_map = delta if isinstance(delta, Mapping) else {}
    modified = _str_paths(pub.get("promotedModified"))
    created = _str_paths(pub.get("promotedCreated"))
    written = _str_paths(delta_map.get("written"))
    removed = _str_paths(delta_map.get("removed"))
    parts: list[str] = []
    if modified or created:
        if modified:
            parts.append(f"edited={modified}")
        if created:
            parts.append(f"created={created}")
    elif written:
        parts.append(f"edited={written}")
    if removed:
        parts.append(f"deleted={removed}")
    return ", ".join(parts)


def _build_completed_outcome(
    receipt_path: Path, result: CurationRunResult, code_tree: str, memory_tree: str
) -> tuple[dict[str, Any], bool]:
    latest = _read_receipt_safe(receipt_path)
    inner_ok = (
        result.inner_seats_archived and latest is not None and not pipeline_inner_seat_ids(latest)
    )
    comp_ok = result.ok if result.computation_ok is None else result.computation_ok
    flushed = result.evidence_flushed
    trees_ok = code_tree != "unreadable" and memory_tree != "unreadable"
    overall_ok = result.ok and comp_ok and flushed and inner_ok and trees_ok
    stop = (
        "unreadable_candidate_tree"
        if not trees_ok
        else (result.stop_reason or ("completed" if overall_ok else "failed"))
    )
    raw_phases = getattr(result, "phases", None)
    phases = raw_phases if isinstance(raw_phases, Mapping) else {}
    stop_p = phases.get("stop") if isinstance(phases.get("stop"), Mapping) else {}
    internal = str(stop_p.get("reason") or getattr(result, "stop_reason", "") or "") or stop
    stages = [k for k in phases if k not in ("stop", "review_context")]
    rev_round = _outcome_review_round(phases, latest)
    surviving_work = _outcome_surviving_work(phases, overall_ok=overall_ok)
    default_msg = "Guided curation completed." if overall_ok else "Guided curation failed."
    detail = (
        f"Candidate tree capture failed (codeTree={code_tree}, memoryTree={memory_tree})."
        if not trees_ok
        else (result.detail or default_msg)
    )
    outcome: dict[str, Any] = {
        "status": "completed" if overall_ok else "failed",
        "stopReason": stop,
        "internalReason": internal,
        "lastStage": stages[-1] if stages else "",
        "detail": detail,
        "computationOk": comp_ok,
        "evidenceFlushed": flushed,
        "innerSeatsArchived": inner_ok,
        "handoffDelivered": False,
        "codeTree": code_tree,
        "memoryTree": memory_tree,
        "checkpointPath": result.checkpoint_path,
        "roundDir": result.out_dir,
        "pendingDelivery": None,
        "counts": dict(result.counts),
    }
    if rev_round is not None:
        outcome["reviewRound"] = rev_round
    if surviving_work:
        outcome["survivingWork"] = surviving_work
    if isinstance(partial_ext := phases.get("publication_partial_effects"), Mapping):
        outcome["partialExternalEffects"] = dict(partial_ext)
    if isinstance(rb_errs := phases.get("rollback_errors"), list) and rb_errs:
        outcome["rollbackErrors"] = list(rb_errs)
    return outcome, overall_ok


def _finalize_and_deliver(
    target: _CommitTarget,
    outcome: dict[str, Any],
    *,
    overall_ok: bool,
    is_failure: bool = False,
    candidate_sender: Callable[..., dict[str, Any]] | None = None,
) -> int:
    committed: dict[str, Any] | None = None
    with (
        contextlib.suppress(TerminationRequested),
        defer_sigterm_during_commit(allow_already_received=True),
    ):
        committed = _commit_terminal_receipt(
            target.receipt_path, target.receipt, outcome, target.report_path
        )
    if committed is None:
        return 1
    stop = str(outcome.get("stopReason") or ("failed" if is_failure else ""))
    payload: dict[str, Any] = {
        "status": "completed" if overall_ok else "failed",
        "ok": overall_ok,
        "stopReason": stop,
        "internalReason": str(outcome.get("internalReason") or stop),
        "computationOk": bool(outcome.get("computationOk")),
        "evidenceFlushed": bool(outcome.get("evidenceFlushed")),
        "innerSeatsArchived": bool(outcome.get("innerSeatsArchived")),
        "handoffDelivered": bool(outcome.get("handoffDelivered")),
        "detail": str(outcome.get("detail") or ""),
        "reportPath": target.report_path.as_posix(),
    }
    if not is_failure:
        payload.update(
            codeTree=str(outcome.get("codeTree") or ""),
            memoryTree=str(outcome.get("memoryTree") or ""),
            counts=outcome.get("counts"),
        )
    emit_journal_event_for_receipt(committed, "run_terminal", **payload)
    _try_write_report(
        target.report_path, committed, committed.get("pipelineOutcome") or outcome, target.round_dir
    )
    should_drain = (not is_failure) or outcome.get("stopReason") != "authority_mismatch"
    if should_drain and target.runtime is not None:
        sender = (candidate_sender or deliver_candidate_to_reviewer) if overall_ok else None
        with contextlib.suppress(TerminationRequested, Exception):
            updated = drain_pipeline_delivery_intents(
                target.runtime,
                target.receipt_path,
                expected_receipt=committed,
                candidate_sender=sender,
            )
            if updated is not None:
                _try_write_report(
                    target.report_path,
                    updated,
                    updated.get("pipelineOutcome") or outcome,
                    target.round_dir,
                )
    return 0 if overall_ok else 1


def _record_terminal_failure(target: _CommitTarget, outcome: dict[str, Any]) -> int:
    stderr_log = target.receipt.get("runnerStderrLog")
    if isinstance(stderr_log, str) and stderr_log and stderr_log not in str(outcome.get("detail")):
        outcome = {**outcome, "detail": f"{outcome['detail']} (stderr log: {stderr_log})"}
    return _finalize_and_deliver(target, outcome, overall_ok=False, is_failure=True)


def _commit_and_deliver(
    target: _CommitTarget,
    outcome: dict[str, Any],
    *,
    overall_ok: bool,
    candidate_sender: Callable[..., dict[str, Any]] | None = None,
) -> int:
    return _finalize_and_deliver(
        target,
        outcome,
        overall_ok=overall_ok,
        is_failure=False,
        candidate_sender=candidate_sender,
    )


def _failure_outcome(
    stop_reason: str,
    detail: str,
    code_root: Path | None,
    memory_root: Path | None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "status": "failed",
        "stopReason": stop_reason,
        "detail": detail,
        "computationOk": False,
        "evidenceFlushed": True,
        "innerSeatsArchived": True,
        "handoffDelivered": False,
        "codeTree": _capture_tree(code_root),
        "memoryTree": _capture_tree(memory_root),
        "pendingDelivery": None,
        **extra,
    }


def _exception_failure_outcome(
    error: BaseException, receipt_path: Path, code_root: Path, memory_root: Path
) -> dict[str, Any]:
    latest = _read_receipt_safe(receipt_path)
    inner_ok = latest is not None and not pipeline_inner_seat_ids(latest)
    stop = "terminated" if isinstance(error, TerminationRequested) else "backend_error"
    detail = f"{type(error).__name__}: {error}"
    extra: dict[str, Any] = {"innerSeatsArchived": inner_ok}
    run_res = getattr(error, "run_result", None)
    phases = (
        run_res.phases
        if isinstance(run_res, CurationRunResult) and isinstance(run_res.phases, Mapping)
        else {}
    )
    partial = phases.get("publication_partial_effects")
    if not isinstance(partial, Mapping):
        raw_p = getattr(error, "partial_external_effects", None)
        partial = (
            raw_p.to_summary()
            if hasattr(raw_p, "to_summary")
            else (raw_p if isinstance(raw_p, Mapping) else None)
        )
    if isinstance(partial, Mapping):
        extra["partialExternalEffects"] = dict(partial)
        tag = f"uncompensated_open_questions={json.dumps(dict(partial), sort_keys=True)}"
        if tag not in detail:
            detail = f"{detail}; {tag}"
    rb_errs = phases.get("rollback_errors") or getattr(error, "rollback_errors", None)
    if isinstance(rb_errs, (list, tuple)) and rb_errs:
        extra["rollbackErrors"] = list(rb_errs)
        rtag = f"rollback_errors={json.dumps(list(rb_errs))}"
        if rtag not in detail:
            detail = f"{detail}; {rtag}"
    if isinstance(run_res, CurationRunResult):
        if run_res.checkpoint_path:
            extra["checkpointPath"] = run_res.checkpoint_path
        if surv := _outcome_surviving_work(phases, overall_ok=False):
            extra["survivingWork"] = surv
    return _failure_outcome(stop, detail, code_root, memory_root, **extra)
