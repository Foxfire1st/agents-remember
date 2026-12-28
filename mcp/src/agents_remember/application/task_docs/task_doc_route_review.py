"""Route-review binding machinery for ``task_doc`` (facade-extracted).

The call-level knobs (``TaskDocCall``), the policy gate for branch-addressed
direct execution (``_enforce_branch_addressed_policy``), the leaf/series
contract binding behind ``record_route_review`` (``_RouteReviewBinding``,
``_record_route_review_bound``, ``_require_route_review_binding``), and the
route-review authority rule (``_enforce_route_review_authority``). Extracted
from ``task_doc_tools.py`` so the facade stays under the file-size cap; the
facade re-exports the names its callers import (same pattern as
``task_reopen.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agents_remember.application.task_docs.review_round_stamp import memory_round_stamp
from agents_remember.errors import AgentsRememberError
from agents_remember.kernel.agentic_settings import (
    AgenticSettingsError,
    load_agentic_settings,
)
from agents_remember.kernel.direct_execution_grants import DirectGrantError, require_grant
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.lifecycles.evidence_dependencies import EvidenceDependencyError
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks import RouteReviewRecord, TaskDocument
from agents_remember.tasks.document_refs import ResolvedTaskDocument, TaskDocumentTopology
from agents_remember.tasks.leaf_doc import (
    TerminalLeafResolutionError,
    resolve_terminal_leaf_doc,
)
from agents_remember.worktrees.candidate_identity import resolve_candidate_identity
from agents_remember.worktrees.memory_verdict_ref import require_bound_memory_verdict_ref
from agents_remember.worktrees.review_history import (
    ReviewHistoryError,
    RoundStamps,
    begin_task_review,
    record_task_review,
    review_state_field,
)
from agents_remember.worktrees.route_review import (
    RouteReviewError,
    build_route_addition_block,
    build_route_review,
    document_ref,
)
from agents_remember.worktrees.route_review_scope import (
    build_master_route_review,
    reject_atomic_child_route_review,
)
from agents_remember.worktrees.worktree_contract import WorktreeContract


class TaskDocError(AgentsRememberError):
    """Raised when a task-document operation cannot be completed."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class TaskDocCall:
    """Call-level knobs that are not part of the edit.

    ``branch_addressed`` opts into the policy-gated series-contract binding for
    ``record_route_review`` under sanctioned direct execution.
    """

    dry_run: bool = False
    branch_addressed: bool = False


DEFAULT_TASK_DOC_CALL = TaskDocCall()
"""The ordinary call: a real mutation, worktree-contract binding."""


def _enforce_branch_addressed_policy(
    config: McpRuntimeConfig,
    operation: str,
    branch_addressed: bool,
    leaf: TaskDocumentRef | None,
) -> None:
    """Refuse a branch-addressed call the leaf's grant does not sanction."""
    if not branch_addressed:
        return
    if operation != "record_route_review":
        raise TaskDocError(
            "branch_addressed mode is only defined for record_route_review; "
            f"operation {operation!r} resolves its own contract binding"
        )
    if leaf is None:
        raise TaskDocError(
            "branch_addressed record_route_review names no leaf; "
            "address the leaf document to review"
        )
    try:
        resolved = TaskDocumentTopology(config.coordination_root).resolve(leaf)
    except Exception as error:
        raise TaskDocError(
            f"branch_addressed record_route_review for {leaf.repository}:{leaf.path} "
            f"is refused: no canonical task document: {error}"
        ) from error
    if resolved.document.kind != "subTask":
        raise TaskDocError(
            "branch_addressed record_route_review is defined for a leaf only; "
            f"{leaf.repository}:{leaf.path} is {resolved.document.kind}"
        )
    try:
        require_grant(config.coordination_root, leaf)
    except DirectGrantError as error:
        raise TaskDocError(
            f"branch_addressed record_route_review for {leaf.repository}:{leaf.path} "
            f"is refused: {error.detail}"
        ) from error


@dataclass(frozen=True)
class _RouteReviewBinding:
    """How a route-review call binds its leaf: worktree contract or series branch.

    ``branch_addressed`` opts into the policy-gated series-contract binding used
    by sanctioned direct execution (no leaf worktree); the selected document is
    then the leaf identity itself.
    """

    contract: WorktreeContract | None
    task_root: Path
    selected_path: Path
    branch_addressed: bool = False
    memory_root: Path | None = None


def _record_route_review(
    doc: TaskDocument,
    payload: dict[str, Any] | None,
    contract: WorktreeContract | None,
    task_root: Path,
    selected_path: Path,
) -> TaskDocument:
    """Legacy positional contract (kept): bind a leaf worktree contract review.

    ``task_doc_tool`` records through the binding form
    (``_record_route_review_bound``) so branch_addressed direct execution stays
    available; this positional form preserves the pre-wave-2 call shape and its
    error dialect.
    """
    return _record_route_review_bound(
        doc,
        payload,
        _RouteReviewBinding(
            contract=contract,
            task_root=task_root,
            selected_path=selected_path,
        ),
    )


def _record_route_review_bound(
    doc: TaskDocument,
    payload: dict[str, Any] | None,
    binding: _RouteReviewBinding,
    *,
    settings_limit: int | None = None,
    actual_candidate: str | None = None,
) -> TaskDocument:
    if payload is None:
        raise TaskDocError("record_route_review requires a review object")
    _require_code_route_kind(payload)
    _require_reopened_route_verdict(payload)
    if doc.kind == "master":
        _require_master_route_review_binding(binding)
        contract = binding.contract
        assert contract is not None
        if "addedFindings" in payload and doc.routeReview is not None:
            return _record_routed_addition(
                doc,
                payload,
                binding,
                settings_limit=settings_limit,
                actual_candidate=actual_candidate,
            )
        try:
            review = build_master_route_review(
                contract,
                ResolvedTaskDocument(
                    ref=document_ref(contract, binding.selected_path),
                    path=binding.selected_path,
                    document=doc,
                ),
                _route_payload(payload),
            )
        except (RouteReviewError, ValidationError) as exc:
            raise TaskDocError(str(exc)) from exc
        return _with_route_review_state(
            doc, payload, review, settings_limit=settings_limit, actual_candidate=actual_candidate
        )
    _require_route_review_binding(binding)
    contract = binding.contract
    assert contract is not None  # _require_route_review_binding proves the binding
    try:
        reject_atomic_child_route_review(contract)
    except RouteReviewError as exc:
        raise TaskDocError(str(exc)) from exc
    if "addedFindings" in payload and doc.routeReview is not None:
        return _record_routed_addition(
            doc, payload, binding, settings_limit=settings_limit, actual_candidate=actual_candidate
        )
    try:
        review = build_route_review(
            contract,
            ResolvedTaskDocument(
                ref=document_ref(contract, binding.selected_path),
                path=binding.selected_path,
                document=doc,
            ),
            _route_payload(payload),
            branch_addressed=binding.branch_addressed,
        )
    except (RouteReviewError, ValidationError) as exc:
        raise TaskDocError(str(exc)) from exc
    return _with_route_review_state(
        doc, payload, review, settings_limit=settings_limit, actual_candidate=actual_candidate
    )


def repo_root_opt(config: McpRuntimeConfig, repo_id: str) -> Path | None:
    """Return the repository root for ``repo_id``, or ``None`` when unknown."""
    try:
        repository = config.repositories[repo_id]
    except KeyError:
        return None
    path = getattr(repository, "path", None)
    return Path(path) if path is not None else None


def review_settings_limit(coordination_root: Path) -> int:
    """The review-round number in force: the settings file's, or the default.

    MIK-R116 rule 1: ``begin_review`` takes the limit from
    ``orchestration.loops.defaults.maxRounds`` as the settings file names it
    when the round is begun, so a changed number holds for the next round
    without a server restart. An unreadable settings file refuses the round
    with the reason the settings give, and no round is counted.
    """

    try:
        return load_agentic_settings(coordination_root).loops.defaults.max_rounds
    except AgenticSettingsError as exc:
        raise TaskDocError(f"review-settings-unreadable: {exc}") from exc


def _begin_task_review_bound(
    doc: TaskDocument,
    payload: dict[str, Any] | None,
    binding: _RouteReviewBinding | None = None,
    *,
    limit: int | None = None,
) -> TaskDocument:
    """Start or resume the one pending review round owned by the task document."""

    del binding
    try:
        return begin_task_review(doc, payload, limit=limit)
    except ReviewHistoryError as exc:
        raise TaskDocError(f"{exc.status}: {exc}") from exc


def candidate_root_for_review(
    contract: WorktreeContract | None,
    repo_root: Path | None,
    *,
    review_kind: str = "code",
    memory_root: Path | None = None,
) -> Path | None:
    """Resolve the candidate root a review record binds through the contract authority.

    A leaf worktree contract binds its exact code worktree; every other shape
    (series contract, branch-addressed direct execution, no contract) falls
    back to the repository root, or ``None`` when even that is unknown. The
    caller resolves the byte identity from the returned root; ``None`` means
    the identity is unproven and admits no same-round record.
    """
    if review_kind == "memory":
        if contract is not None and contract.memory_worktree is not None:
            return contract.memory_worktree
        return memory_root
    if contract is not None and contract.kind == "leaf":
        worktree = contract.code_worktree
        if worktree.is_dir():
            return worktree
    return repo_root


def candidate_identity_for_review(
    config: McpRuntimeConfig,
    contract: WorktreeContract | None,
    repo_id: str,
    payload: dict[str, Any] | None,
) -> str | None:
    """Bind record-only checks to the selected lane's admitted candidate, not its sibling."""
    try:
        lane = review_state_field(payload)
    except ReviewHistoryError as exc:
        raise TaskDocError(f"{exc.status}: {exc}") from exc
    repository = config.repositories.get(repo_id)
    return resolve_candidate_identity(
        candidate_root_for_review(
            contract,
            repo_root_opt(config, repo_id),
            review_kind="memory" if lane == "memoryReviewState" else "code",
            memory_root=repository.memory_root if repository is not None else None,
        )
    )


def _record_task_review_bound(  # noqa: PLR0913 -- the route binding and memory stamps are independent
    doc: TaskDocument,
    payload: dict[str, Any] | None,
    binding: _RouteReviewBinding | None = None,
    *,
    settings_limit: int | None = None,
    actual_candidate: str | None = None,
    recorded_by: RoundStamps | None = None,
) -> TaskDocument:
    """Record review state and publish a route block for a sanctioned code addition."""
    if payload is None:
        raise TaskDocError("record_review requires a review object")
    c = binding.contract if binding else None
    mem = (c.memory_worktree or c.memory_repo_path) if c else None
    memory_root = mem or (binding.memory_root if binding else None)
    try:
        updated = record_task_review(
            doc,
            payload,
            settings_limit=settings_limit,
            actual_candidate=actual_candidate,
            stamps=recorded_by,
            memory_root=memory_root,
        )
        if payload.get("reviewKind") == "memory":
            require_bound_memory_verdict_ref(
                doc.kind,
                doc.id,
                payload.get("verdictRef"),
                contract=binding.contract if binding is not None else None,
                task_root=binding.task_root if binding is not None else None,
            )
    except ReviewHistoryError as exc:
        raise TaskDocError(f"{exc.status}: {exc}") from exc
    if payload.get("reviewKind") == "memory" or "addedFindings" not in payload:
        return updated
    prior = doc.routeReview
    state = updated.reviewState
    if prior is None or state is None:
        return updated
    assert binding is not None
    open_ids = set(state.remainingFindingIds)
    finding_ids = [item.findingId for item in state.addedFindings if item.findingId in open_ids]
    try:
        review = build_route_addition_block(
            binding.task_root, prior, finding_ids, state.addedFindingRounds[-1].verdictRef
        )
    except (RouteReviewError, ValidationError, EvidenceDependencyError) as exc:
        raise TaskDocError(str(exc)) from exc
    return _with_route_record(updated, review)


def _record_routed_addition(
    doc: TaskDocument,
    payload: dict[str, Any],
    binding: _RouteReviewBinding,
    *,
    settings_limit: int | None,
    actual_candidate: str | None,
) -> TaskDocument:
    prior = doc.routeReview
    assert prior is not None
    route = _route_payload(payload)
    units = [unit.model_dump(mode="json", exclude={"evidenceSha256"}) for unit in prior.routes]
    if (
        set(route) != {"verdict", "verdictRef", "routes"}
        or not isinstance(route["verdictRef"], str)
        or route["routes"] != units
    ):
        raise TaskDocError(
            "route-review-invalid: a sanctioned addition names its verdictRef and "
            "reuses the previously recorded routes"
        )
    return _record_task_review_bound(
        doc,
        _state_payload(payload, prior),
        binding,
        settings_limit=settings_limit,
        actual_candidate=actual_candidate,
    )


def with_review_lane_result(
    result: dict[str, Any], doc: TaskDocument, operation: str, payload: dict[str, Any] | None
) -> dict[str, Any]:
    """Retain code state and explicitly identify the lane changed by a review operation."""
    if doc.memoryReviewState is not None:
        result["memoryReviewState"] = doc.memoryReviewState.model_dump(mode="json")
    if operation in {"begin_review", "record_review", "record_route_review"}:
        kind = (payload or {}).get("reviewKind", "code")
        result["reviewKind"] = kind
        if kind == "memory" and result.get("ok"):
            if operation == "begin_review" and doc.memoryReviewState is not None:
                result["updated"] = f"memory review round {doc.memoryReviewState.round} begun"
            elif operation == "record_review":
                result["updated"] = "memory review recorded"
    return result


def _require_code_route_kind(payload: dict[str, Any]) -> None:
    """Memory results publish no code-route evidence and never alter its passed state."""
    try:
        lane = review_state_field(payload)
    except ReviewHistoryError as exc:
        raise TaskDocError(f"{exc.status}: {exc}") from exc
    if lane == "memoryReviewState":
        raise TaskDocError(
            "memory reviews use record_review with reviewKind=memory, not record_route_review"
        )


def _state_payload(payload: dict[str, Any], review: RouteReviewRecord) -> dict[str, Any]:
    """Keep route evidence out of the shared, generic state transition.

    L116-F01: the plane-stamped candidate tree the route builder resolved is
    the reviewer's checked-candidate claim for the generic guard; it travels
    in the state payload, never in route evidence. The authority binding is
    resolved separately from the contract and passed alongside.

    The fixed-list state owns the sanctioned finding and its route. The
    blocking route verdict carries its identifier as an evidence reference.
    """

    _require_code_route_kind(payload)
    state = {
        key: payload[key]
        for key in (
            "verdict",
            "verdictRef",
            "findings",
            "remainingFindingIds",
            "addedFindings",
            "reviewKind",
            "producerChecksConfirmed",
            "assumptions",
            "formalReplay",
        )
        if key in payload
    }
    state["candidateTree"] = review.candidateTree
    return state


def _route_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep fixed-list state fields out of the existing route-review schema."""

    excluded = {
        "findings",
        "remainingFindingIds",
        "addedFindings",
        "reviewKind",
        "producerChecksConfirmed",
        "assumptions",
        "formalReplay",
    }
    return {key: value for key, value in payload.items() if key not in excluded}


def _require_reopened_route_verdict(payload: dict[str, Any]) -> None:
    """A sanctioned addition reopens the verdict; a route PASS cannot survive it.

    The route record is the evidence the closeout door reads. When a sanctioned
    route adds a finding after the list is sealed, the same review must be sent
    as a blocking result, so no existing consumer can keep attesting a current
    PASS for the reopened point.
    """

    if "addedFindings" not in payload:
        return
    if payload.get("verdict") != "block":
        raise TaskDocError(
            "route-review-invalid: a sanctioned addition reopens the verdict for the "
            "point it adds; send the route review as block with its verdictRef, "
            "never as a pass"
        )


def _with_route_review_state(
    doc: TaskDocument,
    payload: dict[str, Any],
    review: Any,
    *,
    settings_limit: int | None = None,
    actual_candidate: str | None = None,
) -> TaskDocument:
    try:
        updated = record_task_review(
            doc,
            _state_payload(payload, review),
            settings_limit=settings_limit,
            actual_candidate=actual_candidate,
        )
    except ReviewHistoryError as exc:
        raise TaskDocError(f"{exc.status}: {exc}") from exc
    return _with_route_record(updated, review)


def _with_route_record(doc: TaskDocument, review: RouteReviewRecord) -> TaskDocument:
    data = doc.model_dump(by_alias=True)
    data["routeReview"] = review.model_dump(mode="json")
    return _validate(data)


def _require_route_review_binding(binding: _RouteReviewBinding) -> None:
    """Refuse a route-review binding that is not exact for its mode."""
    contract = binding.contract
    if contract is None:
        raise TaskDocError(
            "record_route_review requires a contract binding; no leaf worktree "
            f"contract exists for {binding.task_root} -- re-stamp the series "
            "contract (series-contract.md) or use branch_addressed=true for direct "
            "execution"
        )
    if binding.branch_addressed:
        if contract.kind != "series":
            raise TaskDocError(
                "record_route_review branch_addressed mode requires the task-root "
                f"series contract; {contract.contract_path} is a {contract.kind} contract"
            )
        if not binding.selected_path.resolve().is_relative_to(binding.task_root.resolve()):
            raise TaskDocError(
                "record_route_review branch_addressed target is outside the task root"
            )
        return
    if contract.kind != "leaf":
        raise TaskDocError(
            "record_route_review requires the leaf worktree contract; "
            f"{contract.contract_path} is a {contract.kind} contract -- pass the "
            "leaf enclosure contract, or use branch_addressed=true to bind the "
            "task-root series contract for direct execution"
        )
    try:
        resolved = resolve_terminal_leaf_doc(
            binding.task_root,
            contract.leaf_id,
            asserted_path=binding.selected_path,
        )
    except TerminalLeafResolutionError as exc:
        raise TaskDocError(str(exc)) from exc
    if resolved is None or resolved[0].resolve() != binding.selected_path.resolve():
        raise TaskDocError(
            "record_route_review target is not the exact task document bound to the leaf contract"
        )


def _require_master_route_review_binding(binding: _RouteReviewBinding) -> None:
    """Bind master review publication to the canonical series task root."""

    contract = binding.contract
    if contract is None or contract.kind != "series":
        raise TaskDocError("atomic-master route review requires the canonical series contract")
    expected_root = contract.task_root.resolve()
    if binding.task_root.resolve() != expected_root:
        raise TaskDocError(
            "master route review task root does not match the canonical series contract"
        )
    expected_path = expected_root / "task.json"
    if binding.selected_path.resolve() != expected_path:
        raise TaskDocError("master route review must target the canonical task-root task.json")


def _enforce_route_review_authority(
    operation: str,
    original: TaskDocument | None,
    candidate: TaskDocument,
) -> None:
    _enforce_memory_review_authority(operation, original, candidate)
    candidate_review = candidate.routeReview.model_dump_json() if candidate.routeReview else None
    original_review = (
        original.routeReview.model_dump_json()
        if original is not None and original.routeReview is not None
        else None
    )
    if operation == "create" and candidate_review is not None:
        raise TaskDocError(
            "create cannot author route-review evidence; use task_doc.record_route_review"
        )
    if operation == "replace" and candidate_review != original_review:
        raise TaskDocError(
            "replace cannot add, remove, or change route-review evidence; "
            "use task_doc.record_route_review"
        )


def _enforce_memory_review_authority(
    operation: str, original: TaskDocument | None, candidate: TaskDocument
) -> None:
    """Keep the independent memory record under the dedicated review publisher only."""
    before = original.memoryReviewState if original is not None else None
    after = candidate.memoryReviewState
    if operation == "create" and after is not None:
        raise TaskDocError(
            "create cannot author memory-review state; use begin_review/record_review with reviewKind=memory"
        )
    if operation == "replace" and before != after:
        raise TaskDocError(
            "replace cannot change or erase memory-review state; use begin_review/record_review with reviewKind=memory"
        )


def apply_review_operation(  # noqa: PLR0913 -- binds independent contract and config inputs
    operation: str,
    original: TaskDocument,
    payload: dict[str, Any] | None,
    *,
    config: McpRuntimeConfig,
    contract: WorktreeContract | None,
    repo_id: str,
    task_root: Path,
    json_path: Path,
    branch_addressed: bool = False,
) -> TaskDocument:
    limit = review_settings_limit(config.coordination_root)
    if operation == "begin_review":
        return _begin_task_review_bound(original, payload, limit=limit)
    actual = candidate_identity_for_review(config, contract, repo_id, payload)
    repo = config.repositories.get(repo_id)
    mem = repo.memory_root if repo and operation == "record_review" else None
    b = _RouteReviewBinding(contract, task_root, json_path, branch_addressed, mem)
    if operation == "record_review":
        st = memory_round_stamp(
            config.coordination_root, task_root, original, payload, repository=repo_id
        )
        return _record_task_review_bound(
            original, payload, b, settings_limit=limit, actual_candidate=actual, recorded_by=st
        )
    return _record_route_review_bound(
        original, payload, b, settings_limit=limit, actual_candidate=actual
    )


def _validate(data: dict[str, Any]) -> TaskDocument:
    try:
        return TaskDocument.model_validate(data)
    except ValidationError as exc:
        raise TaskDocError(f"invalid task document: {exc}") from exc
