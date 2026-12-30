"""Reopen a terminal atomic series (the series half of the ``task_reopen`` tool).

``worktrees/reopen.py`` owns the tool's entry (``reopen_task``) and the leaf half; a contract of
kind ``series`` is handed to :func:`reopen_series` here. The contract reset both halves apply is in
``worktrees/reopen_reset.py``. The text below the imports was moved from ``reopen.py`` unchanged
when that module was split to stay under the file-size rail.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from agents_remember.errors import ContractSidecarError
from agents_remember.kernel.atomic_write import atomic_write_bytes
from agents_remember.tasks import ReviewState
from agents_remember.tasks.document import TaskDocument
from agents_remember.tasks.document_refs import TaskDocumentRefError, TaskDocumentTopology
from agents_remember.tasks.store import (
    json_path_for,
    read_task_doc,
    write_task_docs,
)

from . import outside_scratch
from .disabled_memory import opt_out_result_fields, subject_for_contract
from .integration.integration_branch_authority import standalone_master_status
from .integration.landing_debt.sidecar import (
    ReopenSidecarBackup,
    archive_and_clear_reopen_sidecars,
    inspect_reopen_sidecars,
    restore_reopen_sidecars,
)
from .integration.lifecycle.lifecycle_enclosure_terminal import (
    restartable_predecessor_contract,
)
from .integration.lifecycle.lifecycle_operation_location import (
    LifecycleOperationLocationError,
    inspect_lifecycle_operation_locator,
    reserve_new_lifecycle_operation_location,
    resume_new_lifecycle_operation_location,
)
from .integration.standalone_pr_landing import is_pr_landed_standalone_candidate
from .modules.args import WorktreeArgs
from .modules.cleanup import cleanup_result
from .modules.git import (
    branch_commit,
    delete_local_branch_at_oid,
    local_branch_ref,
    require_ancestor,
    require_branch_exists,
    require_git,
)
from .modules.guidance import (
    recovery_guidance,
)
from .modules.models import WorktreeCommandResult
from .reopen_reset import (
    _clear_frozen_landing,
    _contract_reopen_facts,
    _ReopenTransitionRefusal,
    _series_recut_reopened_contract,
)
from .scheduling_mode import TERMINAL_SERIES_CLEANUP
from .task_fact_publication import (
    contract_projection_scopes,
    publish_task_fact_mutation,
)
from .worktree_contract import (
    ContractCells,
    WorktreeContract,
    amend_contract,
    contract_publication_text,
    load_contract,
    write_contract,
)

# ---------------------------------------------------------------------------
# The series half: reopening a terminal atomic series (a master).
#
# A completed series was a dead end. AR models ``reopened`` as a legal series cleanup state
# (``scheduling_mode.TERMINAL_SERIES_CLEANUP``) and `series_attach_result` tells the reader to
# "reopen the task with task_reopen", but ``_reopen_blockers`` returned at its leaf-only kind gate
# before any other check, so no tool could set that state: on 2026-09-19 starting one repair leaf
# in this sprint required hand-editing three cells of the master's ``series-contract.md`` and
# injecting a ``parent_task_name`` edge, leaving `worktree_status` reporting a contract mismatch
# against the terminal archive -- an unreviewed, unrepeatable transition, which is the one thing
# this plane exists to prevent (D-49).
#
# The reopen is the series spelling of what ``task_reopen`` already does for a leaf, and it uses
# the same machinery rather than a second implementation of it:
#
# 1. the contract becomes the exact restartable tombstone (``cleanup: reopened`` and every
#    progress cell virgin) -- the state whose predicate the enclosure publication already reads;
# 2. both integration branches are re-cut at the recorded source tips (never moved, and only
#    when the cleanup that retired them left them absent), so a child leaf's lineage resolves;
# 3. the master document is demoted out of ``Completed`` with an audit decision naming the
#    reopen, and a review counter the completion spent is cleared;
# 4. the enclosure root, manifest and journal are re-published as the successor generation of the
#    archived one, which is what tells the terminal archive that this transition was sanctioned
#    instead of tampering -- the new locator carries the exact archived predecessor, and the
#    generation's accepted contract bytes are the LIVE series contract (``cleanup: pending``),
#    because ``reopened`` is itself a terminal series state and would leave the series unable to
#    own the lane.
#
# Steps 1 and 3 publish under the task CAS; step 4 is the guarded enclosure publication that
# proves the tombstone on disk is the predecessor it accepts. If step 4 is interrupted, the
# tombstone is already durable and the reopened series' own predicate lets the same call resume
# exactly that publication rather than rewriting the reset.
#
# There is a second way to arrive here, and it is the one D-58 named. A series reopened by hand
# before step 4 existed -- or by a reopen whose publication was interrupted and then forgotten --
# is already live on disk: ``cleanup: pending``, every progress cell virgin, its integration
# branches carrying the series' own landed work, and a locator that is still terminal-archived.
# The gates above refuse it, correctly for a reset (there is nothing terminal to cut) and
# uselessly in fact, because the only missing half is step 4. So the same call recognises that
# state -- ``_series_is_live_unaddressed`` reads the locator, which is the one fact that separates
# "the generation was collected" from "somebody is mid-transition" -- leaves the branches exactly
# where the series' own work put them, and publishes the successor generation. The publication
# itself is unchanged: the same tombstone proof, the same guards, the same archive citation.

SERIES_REOPEN_AUDIT_INTENT = (
    "task_reopen reset this terminal atomic series and re-published its successor enclosure "
    "generation"
)


@dataclass(frozen=True)
class _SeriesRefRecut:
    """One repository side's integration ref as the reopen found it and would set it."""

    side: str
    repo: Path
    branch: str
    source_branch: str
    tip: str
    action: str
    recorded_landing: str

    def payload(self) -> dict[str, object]:
        return {
            "side": self.side,
            "repository": self.repo.as_posix(),
            "branch": self.branch,
            "sourceBranch": self.source_branch,
            "tip": self.tip,
            "action": self.action,
            "recordedLanding": self.recorded_landing,
        }


@dataclass(frozen=True)
class _SeriesReopenPlan:
    """One reviewed series reopen: the tombstone, the live contract, and the ref plan."""

    contract: WorktreeContract
    tombstone: WorktreeContract
    live: WorktreeContract
    mode: str
    recuts: tuple[_SeriesRefRecut, ...]
    document: TaskDocument | None
    reopened_at: str
    previous_status: str
    frozen_landing: str
    document_note: str = ""

    def previous_landing(self) -> dict[str, str]:
        """The four landing cells the reopen is about to blank, read from the live contract.

        ``_reopened_contract`` clears all four -- correctly, because a reopened series has not
        landed -- so this capture is the only place the successor contract's reader can still
        learn what the re-cut branch was re-cut *from* without opening the terminal archive.
        """

        return {
            "code": self.contract.code_commit or self.contract.integrated_code_commit,
            "memory": (
                self.contract.memory_content_commit
                or self.contract.integrated_memory_content_commit
            ),
            "integratedCode": self.contract.integrated_code_commit,
            "integratedMemory": self.contract.integrated_memory_content_commit,
        }

    def payload(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "seriesRefs": [recut.payload() for recut in self.recuts],
            "previousLanding": self.previous_landing(),
            "reopenedAt": self.reopened_at,
            "previousStatus": self.previous_status,
            "frozenLanding": self.frozen_landing,
            "documentNote": self.document_note or None,
            "enclosureGeneration": {
                "predecessorState": "terminal-archived",
                "publicationKind": "successor-enclosure",
                "auditIntent": SERIES_REOPEN_AUDIT_INTENT,
            },
            "documentReset": (
                {
                    "docPath": (self.contract.task_root / "task.json").as_posix(),
                    "status": "inProgress",
                }
                if self.document is not None
                else None
            ),
        }


def _series_is_reset_tombstone(contract: WorktreeContract) -> bool:
    """Whether this series already carries the exact reopened reset rather than an abandonment."""

    return contract.cleanup == "reopened" and restartable_predecessor_contract(contract)


def _series_recorded_landing(contract: WorktreeContract, side: str) -> str:
    """The exact commit this side's landing is recorded at, closeout cell first.

    A fully integrated series records the landing twice: the closeout cell and the
    integration cell carry the same commit. The integration cell is the fallback for a
    contract whose closeout leg was never stamped, and an empty result is a defect in the
    record rather than a licence -- ``_series_ref_recut`` refuses on it.
    """

    if side == "code":
        return contract.code_commit or contract.integrated_code_commit
    return contract.memory_content_commit or contract.integrated_memory_content_commit


@dataclass(frozen=True)
class _SeriesSide:
    """One repository side of a series line: the branches, and where its landing landed."""

    side: str
    repo: Path
    source_branch: str
    work_branch: str
    recorded_landing: str


def _series_reopen_sides(contract: WorktreeContract) -> tuple[_SeriesSide, ...]:
    """The repository sides a series integration line spans, in code-then-memory order."""

    sides: list[_SeriesSide] = [
        _SeriesSide(
            side="code",
            repo=contract.code_repo_path,
            source_branch=contract.code_source_branch,
            work_branch=contract.code_work_branch,
            recorded_landing=_series_recorded_landing(contract, "code"),
        )
    ]
    if contract.memory_mode == "external" and contract.memory_repo_path is not None:
        sides.append(
            _SeriesSide(
                side="memory",
                repo=contract.memory_repo_path,
                source_branch=contract.memory_source_branch,
                work_branch=contract.memory_work_branch,
                recorded_landing=_series_recorded_landing(contract, "memory"),
            )
        )
    return tuple(sides)


def _series_landing_reachability(side: _SeriesSide) -> str | None:
    """The blocker when this side's landing cannot be placed on the line, or ``None``.

    A *missing* recorded landing is a defect in the record, and there is nothing to rebuild from:
    that is a blocker on every arm that has to **build** a ref, because a branch created from
    nothing would be a fiction. A landing that is present but not an ancestor of the source tip is
    a different fact -- the line moved out from under it -- and it is answered below rather than
    refused here, because the series' own work still exists in this repository.

    The blocker is asked for only on the creating arm. A branch that already exists and is left
    exactly where it stands needs no landing to stand on, which is what lets a series reopened by
    hand -- whose reset blanked all four landing cells -- be re-addressed rather than refused.
    """

    if not side.recorded_landing:
        return (
            f"the {side.side} series contract records no landing commit; the reopen cannot prove "
            "or rebuild the landing this line landed on."
        )
    return None


def _series_landing_reconstruction(
    side: _SeriesSide, tip: str, *, in_flight: bool
) -> _SeriesRefRecut | str | None:
    """What to do with an *existing* integration branch, or ``None`` when there is none.

    The reopen never moves an existing ref, and that promise is one rule in both worlds this route
    serves -- which is why both decisions are taken here, on the same three facts:

    * A **completed** series (``in_flight`` false) recorded its own integration and its cleanup
      retired these branches, so a branch that exists and does not stand on the recorded source tip
      can only be a ref somebody moved. Rewinding or advancing it is exactly what a reset must not
      do silently, so it is refused whatever the landing says.
    * A series that has **not** closed out is in flight: its integration branches are the line it is
      standing on, so a branch ahead of its source tip is the series' own committed work rather
      than a moved ref. ``advance`` records that it is left exactly where it is and nothing is
      created; refusing there would strand the very line the series is landing on.

    Ancestry is what separates the facts: standing on the source tip is ``present``, ahead of it is
    ``advance`` when the series is in flight, and diverged or lagging is refused in both worlds.
    """

    if not require_branch_exists(
        side.repo,
        side.work_branch,
        what=f"the {side.side} integration branch {side.work_branch!r}",
    ):
        return None
    observed = branch_commit(side.repo, side.work_branch)
    if observed == tip:
        return _SeriesRefRecut(
            side.side,
            side.repo,
            side.work_branch,
            side.source_branch,
            tip,
            "present",
            side.recorded_landing,
        )
    if in_flight and require_ancestor(
        side.repo,
        tip,
        observed,
        what=f"the {side.side} source tip ({tip}) against {side.work_branch!r} ({observed})",
    ):
        return _SeriesRefRecut(
            side.side,
            side.repo,
            side.work_branch,
            side.source_branch,
            observed,
            "advance",
            side.recorded_landing,
        )
    return (
        f"the {side.side} integration branch {side.work_branch!r} stands at {observed}, not the "
        f"recorded source tip {tip} of {side.source_branch!r}; the reopen never moves an existing "
        "ref."
    )


def _commanding_sprint_state(contract: WorktreeContract) -> tuple[str, str] | None:
    """The sprint that commands this master, and the status it records, or ``None``.

    A master's branches are restored from its sprint's integration branch, so a missing source
    branch is either a moved line or a sprint that is no longer active. The reopen says which,
    because "this branch does not exist" alone leaves the reader to guess whether the sprint
    it belongs to even owns the lane any more.
    """

    topology = TaskDocumentTopology(contract.coordination_root)
    try:
        master_ref = topology.canonical_ref(contract.repo_name, contract.task_root / "task.json")
        sprint_ref = topology.parent(master_ref)
        if sprint_ref is None:
            return None
        return sprint_ref.key, topology.resolve(sprint_ref).document.status
    except (OSError, TaskDocumentRefError, ValueError):
        return None


def _series_ref_recut(
    side: _SeriesSide,
    *,
    in_flight: bool,
    sprint: tuple[str, str] | None = None,
    retiring: bool = False,
) -> _SeriesRefRecut | str:
    """Plan one side's re-cut, reconstruction, or adoption -- or return the blocker forbidding it.

    Four decisions, in this order, and the order is the whole design:

    1. **The source branch must exist and the work branch must be recorded.** Nothing below can be
       decided without them, and each refusal names which side is missing what.
    2. **An existing ref is never moved** (``_series_landing_reconstruction``): adopted as
       ``present`` when it stands on the source tip, reported as ``advance`` when an in-flight
       series is standing on its own committed work, and refused otherwise. The landing is *not*
       consulted here, because a branch that is left where it stands needs nothing to stand on.
    3. **A missing landing is a blocker** on the creating arm: there is nothing to rebuild from.
    4. **A retired branch is re-created at the source tip when the landing is still on that line**
       -- the case the reopen was built for -- and **at the recorded landing when it is not**
       (``reconstructed``). The re-cut target is the source tip because a work branch recreated at
       the old landing would sit *behind* the source and the next integration could not
       fast-forward. When the source line no longer contains the landing, that reasoning inverts:
       re-cutting at the source tip would publish a branch that does not contain the work the series
       already landed, so the reopen rebuilds the branch at the landing instead and reports it. The
       series' work is preserved, the branch is visibly behind its source, and the ordinary
       ``worktree_sync`` remedy applies to that -- refusing here would strand a master whose only
       fault is that its source line moved.
    """

    try:
        source_present = bool(side.source_branch) and require_branch_exists(
            side.repo,
            side.source_branch,
            what=f"the {side.side} series source branch {side.source_branch!r}",
        )
        if not source_present:
            closed = (
                f" Its commanding sprint {sprint[0]!r} records status {sprint[1]!r}: a sprint "
                "that is no longer active no longer carries the integration branch its masters "
                "are restored from."
                if sprint is not None and sprint[1] != "inProgress"
                else ""
            )
            return (
                f"the {side.side} series source branch {side.source_branch!r} does not exist in "
                f"{side.repo}.{closed}"
            )
        if not side.work_branch:
            return f"the {side.side} series integration branch is not recorded in the contract."
        tip = branch_commit(side.repo, side.source_branch)
        if not retiring:
            decision = _series_landing_reconstruction(side, tip, in_flight=in_flight)
            if decision is not None:
                return decision
        blocker = _series_landing_reachability(side)
        if blocker is not None:
            return blocker
        recorded_oid = require_git(
            side.repo,
            ["rev-parse", "--verify", "--quiet", f"{side.recorded_landing}^{{commit}}"],
        )
        action: Literal["re-cut", "reconstructed"] = (
            "re-cut"
            if require_ancestor(
                side.repo,
                recorded_oid,
                tip,
                what=(
                    f"the {side.side} recorded landing ({recorded_oid}) against "
                    f"{side.source_branch!r}"
                ),
            )
            else "reconstructed"
        )
        return _SeriesRefRecut(
            side.side,
            side.repo,
            side.work_branch,
            side.source_branch,
            tip,
            action,
            recorded_oid,
        )
    except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
        return f"the {side.side} series repository cannot be read ({exc})."


def _landing_rationale(previous_status: str, previous_landing: dict[str, str]) -> str:
    """The audit sentence recording what the reopen reset, and what it landed on.

    Both arrivals write this same decision, so both are named in it: the reset cuts, rebuilds or
    advances the integration branches without ever moving an existing ref, and the re-addressing
    arrival leaves them exactly where the series' own landed work put them. The review counter the
    completion spent is cleared with the status, so the next round is an ordinary first round rather
    than one billed against a budget the reopened series never spent.
    """

    return (
        f"task_reopen reset the terminal atomic series contract (review/closeout/integration "
        f"cleared, cleanup=reopened) so it owns the lane again, re-cut, rebuilt or advanced its "
        f"integration branches without ever moving an existing ref, cleared the review counter the "
        f"completion had spent, and re-published its enclosure generation with the archived one as "
        f"its predecessor. Child leaves start under this master exactly as they did before it "
        f"completed. Document status before the reopen: {previous_status!r}. Recorded landing "
        f"before the reset: code {previous_landing['code']!r}, memory "
        f"{previous_landing['memory']!r}; the reset blanks those cells, so they are recorded here "
        f"rather than lost."
    )


def _series_in_flight(contract: WorktreeContract) -> bool:
    """Whether the series still owns its integration line rather than having completed it.

    Read from the two progress cells a completion itself writes. ``cleanup`` deliberately cannot
    decide this: the reopen rewrites that marker as its own first durable step, so keying the ref
    rule on it would make the rule's answer depend on whether the reset had already been written --
    which is exactly the difference between the first attempt and its resume.
    """

    return contract.closeout_status != "completed" and contract.integration_status != "completed"


def _series_is_live_unaddressed(contract: WorktreeContract) -> bool:
    """Whether this series is live but the enclosure generation at its address was collected.

    ``cleanup: pending`` is not a terminal series state, so the ordinary gate refuses it -- and
    that is right for a reset, which may only cut a retired line. But there is a second way to
    arrive here: the series *was* reopened (by hand, before this route existed, or by a reopen
    whose successor publication was interrupted) and then kept landing work. Its contract is live,
    its integration branches carry that work, and the only thing missing is the successor
    generation the reopen's last step publishes.

    The locator is what tells the two apart. A series is only in this state when the generation at
    its exact address is terminal-archived -- collected after terminal archive proof -- and its
    closeout and integration are both untouched, so nothing is mid-transition underneath the
    publication. Every other live contract is somebody else's business and stays refused.
    """

    if contract.kind != "series" or contract.cleanup != "pending":
        return False
    if contract.closeout_status != "not-started" or contract.integration_status != "not-started":
        return False
    observation = inspect_lifecycle_operation_locator(
        contract.coordination_root,
        contract.contract_path,
    )
    return observation.state == "terminal-archived"


def _review_state_carries_history(state: ReviewState | None) -> bool:
    """Whether a series reopen has a review counter to clear.

    The rule is that a reopened master's counter is 0: the rounds that ran belong to the
    completion being reopened, and carrying them forward would bill the next review against a
    budget it never spent -- and at the cap would make the settings rounds read as an
    exhausted one, which is the difference between an ordinary first round and a round that
    needed an approval. A document that carries no review state, or an all-zero one, has
    nothing to clear and is left exactly as it is.
    """

    if state is None:
        return False
    return bool(
        state.round
        or state.pending
        or state.baselineFindings
        or state.remainingFindingIds
        or state.approval is not None
        or state.developerApproval is not None
        or state.additionalRounds
    )


def _plan_series_document_reset(
    contract: WorktreeContract,
    *,
    previous_landing: dict[str, str],
) -> tuple[TaskDocument | None, str | None, str, str, str]:
    """Prevalidate the demotion of the master document the series belongs to.

    Returns ``(document, blocker, reopened_at, previous_status, document_note)``. The stamp and the
    status are report facts only: nothing writes ``reopenedAt`` into the document, because it is not
    a declared field and ``TaskDocument`` is strict.

    A missing or malformed document is a **report fact, not a blocker** (ratchet sweep, `R3`). The
    reopen's object is the contract, the refs and the enclosure generation; the document is only
    what the master's own status is written through. Blocking the whole reopen on the document made
    a master unrecoverable for a reason that does not hold -- a seat can repair ``task.json``
    afterwards, and the branches, the successor generation and the lane are what it needs in hand to
    do that. A document that exists and is *not* a master is still refused, because a series
    contract whose task root holds a leaf document is a different task than the one this reopen
    would reset.

    A document that is already open and whose review state carries no history is left exactly as it
    is. One that carries history is written even when its status needs no change, to clear that
    history: the reopened master's counter is zero, and a counter is not the lane.
    """

    master_path = contract.task_root / "task.json"
    if not master_path.exists():
        return (None, None, "", "", f"series task document is missing: {master_path}")
    try:
        master = read_task_doc(master_path)
    except (OSError, ValueError) as exc:
        return (None, None, "", "", f"series task document is unreadable: {master_path}: {exc}")
    if master.kind != "master":
        return (None, f"series task document is not a master: {master_path}", "", "", "")
    stamp = datetime.now(UTC).astimezone().strftime("%Y-%m-%dT%H:%M")
    reopen_document = master.status == "Completed"
    clear_review = _review_state_carries_history(master.reviewState)
    if not reopen_document and not clear_review:
        # Already open with nothing spent: the reopen still publishes its successor generation,
        # and the master's own status is not this operation's to change.
        return (None, None, stamp, master.status, "")
    data = master.model_dump(by_alias=True)
    data["status"] = "inProgress"
    if clear_review:
        data["reviewState"] = ReviewState().model_dump(by_alias=True)
    data.setdefault("decisions", []).append(
        {
            "at": stamp,
            "decision": f"Series {contract.task_name} reopened under its original id.",
            "rationale": _landing_rationale(master.status, previous_landing),
        }
    )
    return (TaskDocument.model_validate(data), None, stamp, master.status, "")


def _is_completed_uncleaned_series(contract: WorktreeContract) -> bool:
    """Whether a pending-cleanup series completed integration and can be collected before reopen."""

    if contract.kind != "series" or contract.cleanup != "pending":
        return False
    if contract.integration_status != "completed":
        return False
    if contract.closeout_status == "completed":
        return True
    return (
        is_pr_landed_standalone_candidate(contract)
        and standalone_master_status(contract) is not None
    )


def _recut_tip_for_side(recuts: list[_SeriesRefRecut], side: str) -> str | None:
    for recut in recuts:
        if recut.side == side and recut.action == "re-cut":
            return recut.tip
    return None


def _series_reopen_plan(
    contract: WorktreeContract,
    *,
    retiring_branches: frozenset[str] = frozenset(),
) -> _SeriesReopenPlan | WorktreeCommandResult:
    """Prevalidate one series reopen without writing any part of it."""

    blockers: list[str] = []
    if contract.leaf_id:
        blockers.append(f"series contract carries a leaf id {contract.leaf_id!r}.")
    live = _series_is_live_unaddressed(contract)
    completed_uncleaned = _is_completed_uncleaned_series(contract)
    if (
        not live
        and not _series_is_reset_tombstone(contract)
        and contract.cleanup not in TERMINAL_SERIES_CLEANUP
        and not completed_uncleaned
    ):
        blockers.append(
            f"series cleanup is {contract.cleanup!r}, not a terminal series state "
            f"({', '.join(sorted(TERMINAL_SERIES_CLEANUP))})."
        )
    in_flight = _series_in_flight(contract)
    sprint = _commanding_sprint_state(contract)
    recuts: list[_SeriesRefRecut] = []
    for side in _series_reopen_sides(contract):
        planned = _series_ref_recut(
            side,
            in_flight=in_flight,
            sprint=sprint,
            retiring=side.side in retiring_branches,
        )
        if isinstance(planned, str):
            blockers.append(planned)
        else:
            recuts.append(planned)
    previous_landing = {
        "code": contract.code_commit or contract.integrated_code_commit,
        "memory": contract.memory_content_commit or contract.integrated_memory_content_commit,
        "integratedCode": contract.integrated_code_commit,
        "integratedMemory": contract.integrated_memory_content_commit,
    }
    (
        document,
        document_blocker,
        reopened_at,
        previous_status,
        document_note,
    ) = _plan_series_document_reset(contract, previous_landing=previous_landing)
    if document_blocker is not None:
        blockers.append(document_blocker)
    if blockers:
        return WorktreeCommandResult(
            2,
            {
                "state": "blocked",
                **_contract_reopen_facts(contract),
                "blockers": blockers,
                "summary": (
                    "Reopen refused: a terminal atomic series is reopened when its enclosure "
                    "root was collected after terminal archive proof and its recorded landing can "
                    "be rebuilt, and a series that is already live at an address whose generation "
                    "was collected is re-addressed instead; this one is neither. "
                    + " ".join(blockers)
                ),
            },
        )
    tombstone = (
        contract
        if _series_is_reset_tombstone(contract)
        else _series_recut_reopened_contract(
            contract,
            code_recut_tip=_recut_tip_for_side(recuts, "code"),
            memory_recut_tip=_recut_tip_for_side(recuts, "memory"),
        )
    )
    return _SeriesReopenPlan(
        contract=contract,
        tombstone=tombstone,
        live=amend_contract(tombstone, ContractCells(cleanup="pending")),
        mode="publish" if (live or tombstone == contract) else "reset",
        recuts=tuple(recuts),
        document=document,
        reopened_at=reopened_at,
        previous_status=previous_status,
        frozen_landing=_clear_frozen_landing(contract, dry_run=True),
        document_note=document_note,
    )


class _ReopenRollbackError(RuntimeError):
    """Series reopen failed and rollback could not revert every created ref."""


@dataclass
class _SeriesReopenPublication:
    """The CAS-guarded half of one series reopen: refs, tombstone contract, master document."""

    plan: _SeriesReopenPlan
    documents: tuple[TaskDocument, ...] | None = None
    recuts: tuple[_SeriesRefRecut, ...] | None = None

    def prepared_documents(self) -> tuple[TaskDocument, ...]:
        return tuple(self.documents or ())

    def validate(self) -> None:
        current = load_contract(self.plan.contract.contract_path)
        if current != self.plan.contract:
            raise _ReopenTransitionRefusal(
                "the terminal series contract changed after reopen preflight"
            )
        replanned = _series_reopen_plan(current)
        if isinstance(replanned, WorktreeCommandResult):
            raise _ReopenTransitionRefusal(str(replanned.payload["summary"]))
        if replanned.recuts != self.plan.recuts or replanned.tombstone != self.plan.tombstone:
            raise _ReopenTransitionRefusal(
                "the series integration refs moved after reopen preflight"
            )
        try:
            inspect_reopen_sidecars(current)
        except ContractSidecarError as error:
            raise _ReopenTransitionRefusal(f"invalid landing sidecar: {error}") from error
        self.documents = (replanned.document,) if replanned.document is not None else ()
        self.recuts = replanned.recuts

    def projection_scopes(self) -> tuple:
        return contract_projection_scopes(
            self.plan.contract,
            tuple(
                (json_path_for(self.plan.contract.task_root, doc), doc)
                for doc in self.prepared_documents()
            ),
        )

    def publish(self) -> tuple[_SeriesRefRecut, ...]:
        if self.recuts is None:
            raise _ReopenTransitionRefusal("series reopen batch was not prepared under task CAS")
        contract = self.plan.contract
        originals = self._original_artifacts()
        created: list[tuple[Path, str, str]] = []
        sidecar_backup = ReopenSidecarBackup(originals=(), archived=())
        try:
            for recut in self.recuts:
                if recut.action == "re-cut":
                    target_oid = recut.tip
                elif recut.action == "reconstructed":
                    # At the recorded landing, not at the source tip: this branch has to carry the
                    # work the series already landed, and the tip no longer contains it.
                    target_oid = recut.recorded_landing
                else:
                    continue
                ref = local_branch_ref(recut.branch)
                require_git(recut.repo, ["update-ref", ref, target_oid, "0" * len(target_oid)])
                created.append((recut.repo, recut.branch, target_oid))
            archive_stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            sidecar_backup = archive_and_clear_reopen_sidecars(
                contract,
                archive_dir=contract.task_root / "notes" / "reopen-sidecars" / archive_stamp,
            )
            write_contract(contract.contract_path, self.plan.tombstone)
            docs = self.prepared_documents()
            if docs:
                write_task_docs(contract.task_root, list(docs))
        except BaseException as publish_error:
            try:
                self._restore(originals, created, sidecar_backup)
            except BaseException as rollback_error:
                raise _ReopenRollbackError(
                    f"series reopen publication and rollback both failed: {rollback_error}"
                ) from publish_error
            raise
        return self.recuts

    def _original_artifacts(self) -> dict[Path, bytes | None]:
        contract = self.plan.contract
        paths = {contract.contract_path}
        master_path = contract.task_root / "task.json"
        paths.add(master_path)
        paths.add(master_path.with_suffix(".md"))
        return {path: path.read_bytes() if path.exists() else None for path in paths}

    def _restore(
        self,
        originals: dict[Path, bytes | None],
        created: list[tuple[Path, str, str]],
        sidecar_backup: ReopenSidecarBackup,
    ) -> None:
        errors: list[str] = []
        try:
            restore_reopen_sidecars(sidecar_backup)
        except BaseException as error:
            errors.append(f"sidecar restore failed: {error}")
        for path, payload in originals.items():
            try:
                if payload is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write_bytes(path, payload)
            except BaseException as error:
                errors.append(f"artifact restore failed for {path}: {error}")
        for repo, branch, expected_oid in reversed(created):
            outcome = delete_local_branch_at_oid(
                repo,
                branch,
                expected_oid,
                reason="agents-remember series reopen rollback",
            )
            if not outcome.deleted and not outcome.already_absent:
                errors.append(f"branch rollback preserved {branch!r} in {repo}: {outcome.reason}")
        if errors:
            raise RuntimeError("; ".join(errors))


def _predecessor_generation(tombstone: WorktreeContract) -> str:
    """The outside scratch generation the terminal predecessor recorded, or ``""``."""

    record = outside_scratch.recorded_root(tombstone)
    return record.generation if record is not None else ""


def _publish_series_successor(plan: _SeriesReopenPlan) -> WorktreeCommandResult | None:
    """Re-publish the enclosure generation the archived one authorizes, or report the failure."""

    live = plan.live
    # MIK-R207 rule 1: a successor generation carries its own outside scratch root, folded
    # from the terminal predecessor's generation, and records it in the text being pinned.
    published = outside_scratch.with_root_record(
        live,
        predecessor_generation=_predecessor_generation(plan.tombstone),
        new_generation=True,
    )
    text = contract_publication_text(published.contract_path, published)
    try:
        observed = inspect_lifecycle_operation_locator(
            published.coordination_root,
            published.contract_path,
        )
        if observed.state == "terminal-archived":
            reserve_new_lifecycle_operation_location(
                published,
                contract_text=text,
                predecessor_contract=plan.tombstone,
                audit_intent=SERIES_REOPEN_AUDIT_INTENT,
            )
        resume_new_lifecycle_operation_location(
            published,
            contract_text=text,
            audit_intent=SERIES_REOPEN_AUDIT_INTENT,
        )
    except LifecycleOperationLocationError as error:
        return WorktreeCommandResult(
            2,
            {
                "state": "reopen-publication-interrupted",
                "status": error.status,
                **_contract_reopen_facts(plan.tombstone),
                "summary": (
                    "The series reset is durable but its enclosure generation was not published: "
                    + error.detail
                ),
                "detail": error.detail,
                "expected": error.expected,
                "observed": error.observed,
                "nextAction": "resume-reopen-publication",
                "nextTool": "task_reopen",
                "nextArgs": {"contract_path": live.contract_path.as_posix(), "dry_run": False},
            },
        )
    except (OSError, RuntimeError, ValueError) as exc:
        return WorktreeCommandResult(
            2,
            {
                "state": "reopen-publication-interrupted",
                **_contract_reopen_facts(plan.tombstone),
                "summary": (
                    "The series reset is durable but its enclosure generation could not be "
                    f"published: {type(exc).__name__}: {exc}"
                ),
                "nextAction": "resume-reopen-publication",
                "nextTool": "task_reopen",
                "nextArgs": {"contract_path": live.contract_path.as_posix(), "dry_run": False},
            },
        )
    return None


def _series_start_guidance(plan: _SeriesReopenPlan, summary: str) -> dict[str, object]:
    """The next move out of a reopened series: a normal child-leaf start under this master.

    The order is load-bearing and is stated rather than left to be learned by refusal: the new
    leaf's master row must be authored (with its ``file`` cell -- ``set_subtask`` does not
    derive one) while the master is open, and the leaf starts after the reopen. Starting
    before the reopen is what reads this contract as a stale terminal artifact.
    """

    contract = plan.live
    repo_task_root = contract.coordination_root / "tasks" / contract.repo_name
    relative = contract.task_root.relative_to(repo_task_root)
    args: dict[str, object] = {"repo_id": contract.repo_name, "task_name": contract.task_name}
    if len(relative.parts) > 1:
        args["parent_task"] = relative.parts[-2]
    guidance = recovery_guidance(
        "start_reopened_task",
        tool="worktree_start",
        args=args,
        required_args=["worktree_name", "leaf_id"],
    )
    return {
        **guidance,
        "nextStep": {"summary": summary, **guidance},
        "reopenOrder": [
            "task_reopen (this call) -- the master is open again and owns the lane",
            "task_doc set_subtask with the row's `file` cell supplied",
            "task_doc create for the new leaf's own task document",
            "worktree_start for that leaf under this master",
        ],
    }


def _collect_completed_uncleaned(
    contract: WorktreeContract, *, dry_run: bool
) -> tuple[WorktreeCommandResult | None, frozenset[str]]:
    """Collect a completed master whose cleanup was never run, before reopening it.

    Returns ``(refusal_result, retiring_branch_sides)`` where ``retiring_branch_sides`` names the
    repository sides whose cleanup preview proved ``would_delete=True`` during ``dry_run=True``.
    """

    if not _is_completed_uncleaned_series(contract):
        return None, frozenset()
    result = cleanup_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            approved=not dry_run,
            dry_run=dry_run,
        )
    )
    if result.returncode != 0:
        return result, frozenset()
    if not dry_run:
        return None, frozenset()
    branches = result.payload.get("branches")
    retiring: set[str] = set()
    if isinstance(branches, dict):
        for side_name, info in branches.items():
            if isinstance(info, dict) and info.get("would_delete") is True:
                retiring.add(str(side_name))
    return None, frozenset(retiring)


def _admitted_series_reopen(
    contract: WorktreeContract, *, dry_run: bool
) -> WorktreeCommandResult | tuple[WorktreeContract, frozenset[str]]:
    """The contract and retiring sides this reopen plans against, or a refusal result."""

    if contract.memory_mode != "external":
        fields = opt_out_result_fields(
            subject_for_contract(contract),
            "task_reopen",
            "series",
        )
        return WorktreeCommandResult(
            2,
            {
                "state": fields["status"],
                "summary": fields["detail"],
                **fields,
            },
        )
    collected, retiring = _collect_completed_uncleaned(contract, dry_run=dry_run)
    if collected is not None:
        return collected
    if dry_run:
        return contract, retiring
    # The collection above rewrote the contract through the cleanup transaction; plan against
    # what it left behind, not against the copy read before it ran.
    return load_contract(contract.contract_path), frozenset()


def _publish_series_reopen_mutation(
    contract: WorktreeContract,
    plan: _SeriesReopenPlan,
) -> tuple[tuple[_SeriesRefRecut, ...], list[dict[str, object]]] | WorktreeCommandResult:
    publication = _SeriesReopenPublication(plan)
    try:
        published = publish_task_fact_mutation(
            contract.coordination_root,
            validate=publication.validate,
            projection_scopes=publication.projection_scopes,
            publication=publication.publish,
        )
    except _ReopenRollbackError as exc:
        return WorktreeCommandResult(
            2,
            {
                "state": "blocked",
                **_contract_reopen_facts(contract),
                "blockers": [f"reopen-transition: {exc}"],
                "summary": (
                    "Reopen failed and rollback was incomplete (concurrently moved refs were "
                    f"preserved): {exc}"
                ),
            },
        )
    except (OSError, _ReopenTransitionRefusal, RuntimeError) as exc:
        return WorktreeCommandResult(
            2,
            {
                "state": "blocked",
                **_contract_reopen_facts(contract),
                "blockers": [f"reopen-transition: {exc}"],
                "summary": (
                    "Reopen refused and restored every contract, ref, and task-document artifact "
                    f"to its pre-call state: {exc}"
                ),
            },
        )
    return published.result, [
        effect.model_dump(by_alias=True) for effect in published.projection_effects
    ]


def reopen_series(contract: WorktreeContract, *, dry_run: bool = False) -> WorktreeCommandResult:
    """Reopen one terminal atomic series as a single journaled, CAS-guarded operation."""

    admitted = _admitted_series_reopen(contract, dry_run=dry_run)
    if isinstance(admitted, WorktreeCommandResult):
        return admitted
    contract, retiring_branches = admitted

    plan = _series_reopen_plan(contract, retiring_branches=retiring_branches)
    if isinstance(plan, WorktreeCommandResult):
        return plan
    if dry_run:
        summary = (
            "Reopen preview: this series would be reset where a reset is due, its integration "
            "branches advanced or re-cut without moving an existing ref, and its enclosure "
            "generation re-published as the successor of the archived one."
        )
        return WorktreeCommandResult(
            0,
            {
                **_contract_reopen_facts(plan.live),
                "state": "would-reopen",
                **plan.payload(),
                "summary": summary,
                **_series_start_guidance(plan, summary),
            },
        )
    published = _publish_series_reopen_mutation(contract, plan)
    if isinstance(published, WorktreeCommandResult):
        return published
    recuts, projection_effects = published
    frozen_cleared = _clear_frozen_landing(contract, dry_run=False)
    interrupted = _publish_series_successor(plan)
    if interrupted is not None:
        return interrupted
    if plan.mode == "publish":
        summary = (
            "Atomic series re-addressed under its original id: its enclosure generation was "
            "re-published with the archived one as its predecessor, and its integration branches "
            "were left exactly where the series' own landed work put them. Start a child leaf "
            "with worktree_start under this master."
        )
    else:
        summary = (
            "Atomic series reopened under its original id: contract review/closeout/integration "
            "reset, lifecycle binding cleared, review counter cleared, integration branches re-cut "
            "at the recorded source tips, and the enclosure generation re-published with the "
            "archived one as its predecessor. Start a child leaf with worktree_start under this "
            "master."
        )
    return WorktreeCommandResult(
        0,
        {
            **_contract_reopen_facts(plan.live),
            "state": "reopened",
            "mode": plan.mode,
            "seriesRefs": [recut.payload() for recut in recuts],
            "previousLanding": plan.previous_landing(),
            "reopenedAt": plan.reopened_at,
            "previousStatus": plan.previous_status,
            "frozenLanding": frozen_cleared,
            "documentNote": plan.document_note or None,
            "doc": plan.payload()["documentReset"],
            "enclosureGeneration": plan.payload()["enclosureGeneration"],
            "projectionEffects": projection_effects,
            "summary": summary,
            **_series_start_guidance(plan, summary),
        },
    )
