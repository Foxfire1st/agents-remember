"""Complete one tool result at the application boundary.

The MCP adapter supplies the tool name and raw use-case result.  This service
selects the wire model, attaches contract guidance, finalizes the token
count, and records the completed call.  Domain observation therefore remains
below the application boundary; the adapter receives a protocol-ready mapping.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any

from agents_remember.application.landing_answer_shapes import (
    _ROLE_MESSAGE_REPLY_HEADROOM_TOKENS,
    TASK_DOC_DIFF_TRUNCATED_MARKER,
    _cut_reply,
    _unretained_diff_marker,
    project_landing_answer,
    project_task_doc_answer,
)
from agents_remember.application.next_step import approval_stop_for, next_step_for
from agents_remember.application.tool_answer_log import (
    DetailRequest,
    LineRequest,
    ToolCallRecord,
    _call_line_dict,
    append_call_line,
    current_tool_call,
    prepare_call_detail,
    prepare_log_folder,
    read_tool_caller,
    resolve_log_roots,
    write_diff_report,
)
from agents_remember.application.tool_build_currentness import current_tool_build_currentness
from agents_remember.application.tool_call_outcome import call_outcome
from agents_remember.models.base import NextStep, ResponseEnvelope
from agents_remember.models.tokens import count_response_tokens
from agents_remember.models.tools.tool_answer import (
    TOOL_ANSWER_OVERFLOW_MAX_TOKENS,
    ShortFormLocation,
    bound_for,
    next_from_next_step,
    short_form,
    strip_envelope,
    truncate_lists,
)
from agents_remember.models.tools.tool_answer_short_fields import declared_short_fields
from agents_remember.models.tools.tool_response import finalize_tool_response
from agents_remember.observer.tool_events import record_tool_completed

type ReplyFit = Callable[[dict[str, Any], int], dict[str, Any]]

_RESPONSE_PATH_FIELDS = ("contractPath", "enclosurePath")
_ARGUMENT_PATH_FIELDS = (
    "contract_path",
    "enclosure_path",
    "contractPath",
    "enclosurePath",
)


def _names_the_same_place(observed: str, expected: str) -> bool:
    """Whether two path spellings name the same contract file, or its immediate directory.

    **What the product actually emits.** Both spellings are set to the contract FILE:
    ``worktrees/modules/guidance.py::contract_next_args`` (:171-176) and
    ``_status_payload_with_landing`` (:443-444), ``application/lifecycle/start_result.py:121`` and
    ``…/lifecycle/reopen.py:104`` all pass ``contract.contract_path.as_posix()`` for
    ``enclosure_path``, and a real ``worktree_status`` response carries both spellings equal and
    the camelCase pair ``None``. So equality is the shape in force today.

    **Why the directory tolerance stays, and how far it goes.** ``enclosure_path`` is the
    *enclosure* address by name, and the enclosure IS the directory that holds the contract
    (``tasks/<repo>/<master>/enclosures/<leaf>/``) -- a future producer that emits the directory
    instead of the file is emitting the same task's address, and refusing it would withhold every
    hint from that producer. The tolerance is therefore exactly the immediate container:
    ``<file>`` and ``dirname(<file>)``. It is NOT "any ancestor": an earlier form of this
    function accepted any directory above the contract (measured: ``/coord/tasks/repo`` → True,
    ``/coord/tasks/repo/own-master`` → True), which is wider than the rule it claimed to be, is
    emitted by no producer, and is `260918-TSIP-L6`'s `F3`. A different task's contract still
    fails both spellings, which is the whole point of the guard.
    """

    if observed.rstrip("/") == expected.rstrip("/"):
        return True
    return PurePosixPath(observed.rstrip("/")) == PurePosixPath(expected.rstrip("/")).parent


def bound_next_step(response: ResponseEnvelope, step: NextStep | None) -> NextStep | None:
    """Omit guidance whose task address contradicts the response's exact address.

    The hint and response must name the same contract. A producer may supply
    explicit recovery guidance, so every address spelling is checked:

    * a response that declares no contract path of its own cannot be validated, and its guidance
      is withheld rather than emitted unchecked. The old form returned the step here
      (``if not response_paths: return step``), which is precisely the hole `T54` came through;
    * every path spelling the guidance carries must name the response's own place -- the same
      contract file, or the directory that immediately contains it -- so one stale spelling is
      enough to withhold the hint. The old form required the guidance's path set to be exactly
      ``{expected}``, which let a hint carrying both spellings through whenever only one of them
      was stale.
    """

    if step is None or step.nextArgs is None:
        return step
    response_paths = {
        value
        for field in _RESPONSE_PATH_FIELDS
        if isinstance((value := getattr(response, field, None)), str) and value
    }
    observed = {
        str(step.nextArgs[field]) for field in _ARGUMENT_PATH_FIELDS if field in step.nextArgs
    }
    if not observed:
        # Guidance that names no artifact cannot contradict anything.
        return step
    if not response_paths:
        return None
    if not all(
        any(_names_the_same_place(path, expected) for expected in response_paths)
        for path in observed
    ):
        return None
    return step


def _attach_contract_guidance(response: ResponseEnvelope, tool_name: str) -> None:
    reading = current_tool_build_currentness()
    if reading is not None:
        response.buildCurrentness = reading
    # An explicit refusal/recovery hint remains authoritative.
    path = next(
        (
            value
            for field in _RESPONSE_PATH_FIELDS
            if isinstance((value := getattr(response, field, None)), str) and value
        ),
        None,
    )
    step = response.nextStep
    if step is None:
        call = current_tool_call()
        argument = call.arguments.get("contract_path") if call is not None else None
        step = approval_stop_for(argument if isinstance(argument, str) else None, tool_name)
    response.nextStep = bound_next_step(response, step or next_step_for(path, tool_name))


@dataclass(frozen=True)
class _LoggedAnswer:
    """Where one call's record went: detail location, errors, line budget."""

    log: str | None
    log_error: str | None
    budget_bytes: int
    log_dir: Path


def _record_answer_log(record: ToolCallRecord, log_dir: Path, budget_bytes: int) -> _LoggedAnswer:
    """Run the folder and detail phases for one call (rule 3)."""
    is_enclosure = record.enclosure_dir is not None
    folder_error = prepare_log_folder(
        log_dir, record.keep_days, is_enclosure, day=record.day, now=record.now
    )
    if folder_error is not None:
        return _LoggedAnswer(None, folder_error, budget_bytes, log_dir)
    log, detail_error, _digest = prepare_call_detail(
        DetailRequest(
            log_dir=log_dir,
            budget_bytes=budget_bytes,
            tool_name=record.tool_name,
            whole_result=record.whole_result,
            result_digest=record.result_digest,
            detail_id=record.detail_id,
        ),
        day=record.day,
        now=record.now,
    )
    return _LoggedAnswer(log, detail_error, budget_bytes, log_dir)


def _append_answer_line(
    record: ToolCallRecord, logged: _LoggedAnswer, *, detail_name: str | None
) -> str | None:
    """Append one call's line whole under the folder budget (rule 3)."""
    line = _call_line_dict(
        record,
        detail_name=detail_name,
        dropped=0,
    )
    return append_call_line(
        LineRequest(log_dir=logged.log_dir, budget_bytes=logged.budget_bytes, line=line),
        day=record.day,
        now=record.now,
    )


def _without_repeated_enclosure(args: dict[str, Any]) -> dict[str, Any]:
    """``args`` without an ``enclosure_path`` that repeats ``contract_path`` byte for byte.

    The rule of ``landing_answer_shapes._strip_redundant_answer_addresses``: no tool takes
    ``enclosure_path`` as an argument, so the repeat carries nothing the next call needs.
    """

    enclosure = args.get("enclosure_path")
    if isinstance(enclosure, str) and enclosure == args.get("contract_path"):
        return {key: value for key, value in args.items() if key != "enclosure_path"}
    return args


def _apply_answer_guard(
    answer: dict[str, Any],
    *,
    final_tokens: int,
    record: ToolCallRecord,
    bound: int,
    location: ShortFormLocation,
) -> tuple[dict[str, Any], bool, int]:
    """Run the guard on the final mapping the caller would get.

    Returns the delivered answer, whether the guard cut, and the delivered
    token count. The guard measures the final mapping including every
    log/logError change: attaching the location can itself take an
    exact-edge answer over its bound.
    """
    if final_tokens <= bound:
        return answer, False, final_tokens
    short, _dropped_fields, _error_cut = short_form(
        answer,
        answer_tokens=final_tokens,
        location=location,
        count=count_response_tokens,
        declared_fields=declared_short_fields(record.tool_name, answer, record.whole_result),
    )
    return short, True, count_response_tokens(short)


def _answer_bound(tool_name: str, arguments: Mapping[str, Any]) -> int:
    """The answer bound for one tool call (rule 4)."""
    task_operation = arguments.get("operation")
    if (
        tool_name == "role_message"
        and not isinstance(task_operation, str)
        and arguments.get("wait") is True
    ):
        # The wait-only exception: a waited reply is another agent's text,
        # not a shaped result. Every other role_message call is shaped.
        task_operation = "wait"
    return bound_for(
        tool_name, operation=task_operation if isinstance(task_operation, str) else None
    )


def _write_delivered_line(
    record: ToolCallRecord,
    logged: _LoggedAnswer,
    answer: dict[str, Any],
    delivered_tokens: int,
    *,
    fit_reply: ReplyFit | None = None,
) -> tuple[dict[str, Any], int, bool]:
    """Write the delivered line; on failure attach, re-guard, retry once.

    Returns the delivered answer, its token count, and whether the guard
    cut. Every late failure re-runs the full guard on the final mapping: a
    late logError can push an ordinary exact-edge answer over its bound,
    and a second failure sentence can push a shed one back over. Once the
    answer is cut, the re-guard ceiling is the 400-token short-form ceiling,
    not the original tool bound: a late addition above 400 re-triggers the
    short form. The first attached error stays; later failures only add to
    the dropped count. A retried line always names the current delivered
    count and cut flag.
    """
    bound = _answer_bound(record.tool_name, record.arguments)
    detail_name = Path(logged.log).name if logged.log is not None else None
    guard_cut = record.guard_cut
    if guard_cut:
        bound = min(bound, TOOL_ANSWER_OVERFLOW_MAX_TOKENS)
    lined = replace(record, answer_tokens=delivered_tokens, guard_cut=guard_cut)
    line_error = _append_answer_line(lined, logged, detail_name=detail_name)
    if line_error is None:
        return answer, delivered_tokens, guard_cut
    if logged.log_error is None:
        answer["logError"] = line_error
    if record.tool_name == "role_message" and isinstance(answer.get("text"), str):
        # Late failure must not lose the waited reply's beginning into the
        # generic short form: refit the prefix after every attachment, with
        # headroom for the newly attached logError, before re-guarding.
        answer = _cut_reply(
            answer,
            headroom=_ROLE_MESSAGE_REPLY_HEADROOM_TOKENS
            + count_response_tokens({"logError": answer["logError"]}),
        )
    if "cut" in answer:
        answer["cut"] = answer.pop("cut")
    if fit_reply is not None and not guard_cut:
        answer = fit_reply(answer, bound)
    location = ShortFormLocation(
        log=logged.log,
        log_error=answer.get("logError") if isinstance(answer.get("logError"), str) else None,
    )
    guarded, cut_now, delivered_tokens = _apply_answer_guard(
        answer,
        final_tokens=count_response_tokens(answer),
        record=record,
        bound=bound,
        location=location,
    )
    answer = guarded
    guard_cut = guard_cut or cut_now
    if guard_cut:
        bound = min(bound, TOOL_ANSWER_OVERFLOW_MAX_TOKENS)
    lined = replace(record, answer_tokens=delivered_tokens, guard_cut=guard_cut)
    retry_error = _append_answer_line(lined, logged, detail_name=detail_name)
    if retry_error is not None:
        # No replacement: the first failure stays attached; the retry only
        # counts as dropped. Re-guard in case the retry changed the mapping.
        if fit_reply is not None and not guard_cut:
            answer = fit_reply(answer, bound)
        guarded, cut_now, delivered_tokens = _apply_answer_guard(
            answer,
            final_tokens=count_response_tokens(answer),
            record=record,
            bound=bound,
            location=location,
        )
        answer = guarded
        guard_cut = guard_cut or cut_now
    return answer, delivered_tokens, guard_cut


def _attach_log_outcome(
    tool_name: str,
    answer: dict[str, Any],
    log: str | None,
    log_error: str | None,
    diff_report: str | None = None,
) -> dict[str, Any]:
    """Attach the log outcome and settle promises that depend on it.

    The guard measures the final mapping, so the diff-retention marker and
    the waited-reply prefix are settled here, on the final mapping with every
    attachment present: a lost detail file never fabricates a retained-diff
    promise, and the generic overflow guard never strips a reply's text (its
    beginning is kept to the bound here instead). When the whole caller diff
    has its own report, the cut marker names that report -- which survives a
    lost detail file -- instead of the detail file.
    """
    if log is not None:
        answer["log"] = log
    if log_error is not None:
        answer["logError"] = log_error
    if isinstance(answer.get("diff"), str):
        if diff_report is not None:
            answer["diff"] = answer["diff"].replace(
                TASK_DOC_DIFF_TRUNCATED_MARKER,
                f"... (truncated; the whole diff is in {diff_report})\n",
            )
        elif log is None:
            answer["diff"] = answer["diff"].replace(
                TASK_DOC_DIFF_TRUNCATED_MARKER, _unretained_diff_marker(log_error)
            )
    if tool_name == "role_message" and isinstance(answer.get("text"), str):
        answer = _cut_reply(answer, headroom=0)
    return answer


def _attach_caller_diff_report(
    tool_name: str,
    finalized: dict[str, Any],
    answer: dict[str, Any],
    log_dir: Path | None,
    day: str | None,
) -> str | None:
    """Write the whole caller diff as its own report; name it on the answer.

    Returns the report path, or ``None`` when there is no whole diff, no log
    directory, or the report could not be written. The report survives a lost
    detail file; the cut marker names it instead of a fabricated promise.
    """
    whole_diff = finalized.get("diff")
    if not isinstance(whole_diff, str) or not whole_diff or log_dir is None:
        return None
    diff_report = write_diff_report(log_dir, tool_name, whole_diff, day=day)
    if diff_report is not None:
        answer["diffReport"] = diff_report
    return diff_report


def _select_shaped_answer(
    tool_name: str, finalized: dict[str, Any], arguments: dict[str, Any]
) -> dict[str, Any]:
    """Project one validated whole result onto the answer the caller receives.

    The task and landing tools project onto their shaped row; every other
    tool keeps the stripped whole result. A projection that drops everything
    still leaves the stripped whole result, never an empty answer.
    """
    if finalized.get("code") == "server-build-stale":
        return strip_envelope(finalized)
    if tool_name == "task_doc":
        task_operation = arguments.get("operation")
        projected = project_task_doc_answer(
            finalized,
            operation=task_operation if isinstance(task_operation, str) else None,
            dry_run=arguments.get("dry_run") is True,
        )
    else:
        projected = project_landing_answer(tool_name, finalized, arguments)
    return truncate_lists(strip_envelope(projected if projected is not None else finalized))


def complete_tool_response(
    tool_name: str,
    payload: dict[str, Any],
    *,
    config: Any | None = None,
    answer: dict[str, Any] | None = None,
    fit_reply: ReplyFit | None = None,
) -> dict[str, Any]:
    """Validate, enrich, count, shape the answer, log, and observe one result.

    The validated whole result keeps everything the function computed
    (``finalize_tool_response`` is unchanged, so the dashboard and the
    command line, which call the same functions, keep getting the whole
    result). The answer that leaves the server for an agent holds the
    outcome, what the caller needs for its next step, and where the record
    lies -- nothing else (MIK-R108 rules 1-2): the four envelope fields are
    stripped (the count goes to the log line), ``nextStep`` rides as
    ``next``, long lists are cut, and an answer over its bound gets the
    overflow short form with the whole result in the detail file (rule 4).
    For the task and landing tools the answer is additionally projected onto
    that tool's row (MIK-R111 rule 1,
    ``application/landing_answer_shapes.py``); the projection only drops
    keys, so the detail file still holds every field the answer held before.
    Every call is recorded to the daily log (rule 3); a log write that fails
    does not fail the call.

    ``answer``, when given, is the tool's own compact status projection of
    that whole result: the caller receives the projection, while the detail
    file still records the whole result it was projected from. The guard
    still binds the projection, and the log line still carries the whole
    result's digest and byte size.

    A reply fitter can account for the actual delivery metadata before the
    guard measures the answer, including a late log error.
    """
    finalized = finalize_tool_response(
        tool_name,
        payload,
        enrich=lambda response: _attach_contract_guidance(response, tool_name),
    )
    call = current_tool_call()
    arguments: dict[str, Any] = dict(call.arguments) if call is not None else {}
    effective_config = config if config is not None else (call.config if call is not None else None)
    operation = finalized.get("operation")
    if not isinstance(operation, str):
        operation = None
    bound = _answer_bound(tool_name, arguments)
    if answer is not None:
        shaped: dict[str, Any] = dict(answer)
    else:
        shaped = _select_shaped_answer(tool_name, finalized, arguments)
    if "buildCurrentness" in finalized:
        shaped["buildCurrentness"] = finalized["buildCurrentness"]
    answer = shaped
    raw_next_step = answer.pop("nextStep", None)
    next_value = next_from_next_step(raw_next_step if isinstance(raw_next_step, dict) else None)
    if next_value is not None:
        if isinstance(next_value.get("args"), dict):
            # The shared lifecycle guidance carries the contract twice. No tool
            # takes enclosure_path, so the copy that repeats contract_path is
            # dropped before the arguments are compared or delivered.
            next_value["args"] = _without_repeated_enclosure(next_value["args"])
            if answer.get("nextArgs") == next_value["args"]:
                # The derived ``next`` repeats the top-level next-step address
                # the role-launch flow reads; the copy in ``next`` goes and the
                # actionable ``nextArgs`` stays, so a deep-root refusal still
                # fits its bound with its blockers.
                del next_value["args"]
        answer["next"] = next_value
    answer_tokens = count_response_tokens(answer)
    whole_text = _canonical_json(finalized)
    result_bytes = len(whole_text.encode("utf-8"))
    result_digest = hashlib.sha256(whole_text.encode("utf-8")).hexdigest()
    caller = read_tool_caller()
    dest = resolve_log_roots(effective_config, tool_name)
    log_dir = dest.enclosure_dir if dest.enclosure_dir is not None else dest.coord_log_dir
    # Rule 3: the outcome is (ok, code). Only a refusal or a failure
    # carries a code (rule 1); a successful answer's state is not a code.
    outcome = call_outcome(finalized)
    duration_ms = (time.perf_counter() - call.started_perf) * 1000.0 if call is not None else 0.0
    record = ToolCallRecord(
        tool_name=tool_name,
        operation=operation,
        arguments=arguments,
        caller=caller,
        ok=outcome.ok,
        code=outcome.code,
        duration_ms=duration_ms,
        answer_tokens=answer_tokens,
        whole_result=finalized,
        result_bytes=result_bytes,
        result_digest=result_digest,
        guard_cut=False,
        needs_detail=True,
        enclosure_dir=dest.enclosure_dir,
        coord_log_dir=dest.coord_log_dir,
        keep_days=dest.keep_days,
        max_bytes=dest.max_bytes,
        enclosure_max_bytes=dest.enclosure_max_bytes,
        phase_timings_ms=tuple(call.phase_timings_ms()) if call is not None else (),
    )
    logged: _LoggedAnswer | None = None
    if log_dir is not None:
        logged = _record_answer_log(
            record,
            log_dir,
            dest.enclosure_max_bytes if dest.enclosure_dir is not None else dest.max_bytes,
        )
    log = logged.log if logged is not None else None
    log_error = logged.log_error if logged is not None else None
    # F01.9: the whole caller diff gets its own report beside the detail
    # files, independent of the droppable investigation log. When the detail
    # write failed, this report -- not a fabricated detail promise -- is what
    # the cut marker names.
    diff_report = _attach_caller_diff_report(tool_name, finalized, answer, log_dir, record.day)
    # The guard measures the final mapping the caller would get, including
    # every log/logError change: attaching the location can itself take an
    # exact-edge answer over its bound.
    answer = _attach_log_outcome(tool_name, answer, log, log_error, diff_report)
    if fit_reply is not None:
        answer = fit_reply(answer, bound)
    answer, guard_cut, delivered_tokens = _apply_answer_guard(
        answer,
        final_tokens=count_response_tokens(answer),
        record=record,
        bound=bound,
        location=ShortFormLocation(log=log, log_error=log_error),
    )
    if logged is not None:
        lined = replace(record, answer_tokens=delivered_tokens, guard_cut=guard_cut)
        answer, delivered_tokens, _line_guard_cut = _write_delivered_line(
            lined, logged, answer, delivered_tokens, fit_reply=fit_reply
        )
    record_tool_completed(tool_name, finalized, delivered_tokens=delivered_tokens)
    return answer


def _canonical_json(payload: dict[str, Any]) -> str:
    """The canonical JSON form used for whole-result byte accounting."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
