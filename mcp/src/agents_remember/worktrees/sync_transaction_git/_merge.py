"""Exact Git mutations and proofs for resumable code and memory-content sync.

The memory side excludes its root memory.md cache from candidate, conflict, and merge-tree
identity. Code-side files keep ordinary Git semantics, including a file named memory.md.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from agents_remember.kernel.atomic_write import atomic_write_bytes
from agents_remember.kernel.git_command import GitRunnerOptions, run_git, run_git_bytes
from agents_remember.kernel.memory_cache import prepare_memory_cache
from agents_remember.kernel.memory_ignore import with_briefs_ignore
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
from agents_remember.worktrees.activation.sync_activation_policy import (
    AdoptedMergeAdmission,
    AdoptedMergeObservation,
    evaluate_adopted_merge_admission,
    sync_plan_kind_from_str,
    sync_side_kind_from_str,
)
from agents_remember.worktrees.knowledge_crossing import (
    _CROSSING_HISTORY,
    CrossingSyncError,
    apply_crossing,
    clear_crossing_history_close,
    close_crossing_history,
    crossing_plan,
    merge_base,
    merge_structure,
    open_crossing_history,
    restore_crossing_history,
    write_crossing_report,
)
from agents_remember.worktrees.knowledge_validation import (
    LayoutProbeError,
    PairedCode,
    has_layout_marker,
    memory_commit_refusal,
)
from agents_remember.worktrees.modules.git import head_commit
from agents_remember.worktrees.services import CrossingPlanView, worktree_services
from agents_remember.worktrees.sync_transaction_git._base import (
    SideMergeOutcome,
    SyncFastForwardValidationError,
    SyncGitProofError,
    SyncKnowledgeValidationError,
    SyncMergeCommitError,
)
from agents_remember.worktrees.sync_transaction_git._code_merge_commit import (
    commit_bounded_code_merge,
    snapshot_merge_sequencer,
    sync_merge_commit_args,
    verify_committed_code_merge_check,
)
from agents_remember.worktrees.sync_transaction_git._ignore_merge import (
    settle_generated_briefs_ignore,
)
from agents_remember.worktrees.sync_transaction_git._read import (
    _content_pathspec,
    content_conflicts,
    exact_created_head,
    git_status,
    merge_head,
    sample_paths,
    side_merge_completed,
    stashed_parked_paths,
    unmerged_paths,
)
from agents_remember.worktrees.sync_transaction_git._stash import (
    _refresh_memory_cache,
    _remove_memory_cache_from_index,
    _require_sync_git,
    discard_memory_cache_changes,
    ensure_temporary_worktree,
    require_side_checkout,
)
from agents_remember.worktrees.sync_transaction_state import SyncSideRecord

_WHITESPACE_REASON = (
    r"(?:trailing whitespace|space before tab in indent|indent with spaces|tab in indent)"
)
_DIFF_CHECK_FINDING = re.compile(
    r"(?P<header>:[0-9]+: (?:leftover conflict marker|new blank line at EOF\.))\n"
    rf"|(?P<whitespace>:[0-9]+: {_WHITESPACE_REASON}(?:, {_WHITESPACE_REASON})*\.)\n\+[^\n]*\n",
)


def _parent_diff(
    side: SyncSideRecord, parent: str, target: str | None, *options: str
) -> subprocess.CompletedProcess[bytes]:
    # The byte transport preserves CR and LF in pathnames.
    args = ["diff", *(["--cached"] if target is None else []), *options, "--no-color", parent]
    if target is not None:
        args.append(target)
    args.extend(_content_pathspec(side) or ["--"])
    return run_git_bytes(Path(side.worktree), args, GitRunnerOptions(identity={"LC_ALL": "C"}))


def _git_diff_error(result: subprocess.CompletedProcess[bytes]) -> SyncGitProofError:
    detail = result.stderr.strip() or result.stdout.strip()
    return SyncGitProofError(
        detail.decode("utf-8", errors="surrogateescape") or "staged resolution check failed"
    )


def _diff_check_output(side: SyncSideRecord, parent: str, target: str | None = None) -> str:
    checked = _parent_diff(side, parent, target, "--check")
    if checked.returncode == 0:
        return ""
    if checked.returncode == 2 and checked.stdout:
        return checked.stdout.decode("utf-8", errors="surrogateescape")
    raise _git_diff_error(checked)


def _diff_changed_paths(side: SyncSideRecord, parent: str, target: str | None = None) -> set[str]:
    """Read the exact destinations of the same diff, including renamed destinations."""
    changed = _parent_diff(side, parent, target, "--name-only", "-z", "--diff-filter=d")
    if changed.returncode != 0:
        raise _git_diff_error(changed)
    return set(changed.stdout.decode("utf-8", errors="surrogateescape").split("\0")) - {""}


def _finding_owners(
    output: str, offset: int, paths: set[str], longest_path: int
) -> list[tuple[str, re.Match[str]]]:
    """Match the header's path against Git's path list, including paths that contain a colon or LF."""
    owners = []
    limit = offset + longest_path + 1
    separator = output.find(":", offset, limit)
    while separator != -1:
        path = output[offset:separator]
        if path in paths and (match := _DIFF_CHECK_FINDING.match(output, separator)):
            owners.append((path, match))
        separator = output.find(":", separator + 1, limit)
    return owners


def _attributed_findings(
    output: str, parent: str, paths: set[str], changed_on_both: set[str]
) -> tuple[list[tuple[str, str]], str]:
    """Read each finding frame using its owning path, skipping its possible added-line preview."""
    findings: list[tuple[str, str]] = []
    offset = 0
    longest_path = max(map(len, paths), default=0)
    while offset < len(output):
        owners = _finding_owners(output, offset, paths, longest_path)
        if len(owners) != 1:
            return findings, (
                f"Cannot attribute a staged Git diagnostic against {parent} "
                f"to exactly one changed path:\n{output[offset:].rstrip()}"
            )
        path, match = owners[0]
        if path in changed_on_both:
            findings.append((path, match["header"] or match["whitespace"]))
        offset = match.end()
    return findings, ""


def _merge_diff_findings(
    side: SyncSideRecord, *, target: str | None = None, conflict_markers_only: bool = False
) -> tuple[str, ...]:
    """Keep findings absent from both verified merge parents (staged or committed)."""
    task_output = _diff_check_output(side, side.preSyncHead, target)
    incoming_output = _diff_check_output(side, side.sourceCommit, target)
    if not task_output and not incoming_output:
        return ()
    task_paths = _diff_changed_paths(side, side.preSyncHead, target)
    incoming_paths = _diff_changed_paths(side, side.sourceCommit, target)
    changed_on_both = task_paths & incoming_paths
    if not changed_on_both:
        return ()
    task_findings, task_issue = _attributed_findings(
        task_output, side.preSyncHead, task_paths, changed_on_both
    )
    incoming_findings, incoming_issue = _attributed_findings(
        incoming_output, side.sourceCommit, incoming_paths, changed_on_both
    )
    incoming_set = set(incoming_findings)
    common = [
        path + header
        for path, header in task_findings
        if (path, header) in incoming_set
        and (not conflict_markers_only or "leftover conflict marker" in header)
    ]
    return (*common, *(issue for issue in (task_issue, incoming_issue) if issue))


def _staged_merge_findings(side: SyncSideRecord) -> tuple[str, ...]:
    """Keep staged findings absent from both verified merge parents."""
    return _merge_diff_findings(side)


def commit_check_staged_files(side: SyncSideRecord) -> tuple[str, ...] | None:
    """Staged files of a merge stopped at the repository's commit check, else ``None``.

    The content merged and no path is unmerged, but the merge is still the pinned sync
    merge: the commit -- and the pre-commit check it runs -- did not finish (MIK-R61
    rule 12). ``None`` everywhere else, including a merge with genuine content conflicts.
    """

    worktree = Path(side.worktree)
    if merge_head(worktree) != side.sourceCommit or head_commit(worktree) != side.preSyncHead:
        return None
    if content_conflicts(side):
        return None
    # Anything else that stops the commit before the hook is not the commit check: unstaged
    # changes, or staged findings Git reports against both merge parents.
    unstaged = run_git(worktree, ["diff", "--quiet", *_content_pathspec(side)])
    if unstaged.returncode != 0:
        return None
    if _staged_merge_findings(side):
        return None
    staged = run_git(worktree, ["diff", "--cached", "--name-only", "-z", "--", "."])
    if staged.returncode != 0:
        return None
    names = [entry for entry in staged.stdout.split("\0") if entry]
    if side.side == "memory":
        names = [name for name in names if name != "memory.md"]
    return tuple(names) if names else None


def commit_check_report(side: SyncSideRecord) -> dict[str, object] | None:
    """Describe a merge stopped at the repository's commit check (MIK-R61 rule 12).

    Names every staged file and whether the task changed it: a staged file the sync's
    parked candidate holds is the task's, any other is from the carried line. ``None``
    where the side is not stopped at the check.
    """

    staged = commit_check_staged_files(side)
    if staged is None:
        return None
    try:
        parked = set(stashed_parked_paths(side))
    except SyncGitProofError:
        parked = set(sample_paths(side))
    return {
        "side": side.side,
        "staged": list(staged),
        "taskChanged": {path: (path in parked) for path in staged},
    }


def _require_active_merge(side: SyncSideRecord) -> None:
    worktree = Path(side.worktree)
    if head_commit(worktree) != side.preSyncHead or merge_head(worktree) != side.sourceCommit:
        raise SyncGitProofError(f"{side.side} active merge is not the pinned sync merge")


def _reported_repair_debt(
    repository: Path, candidate_tree: str, side: SyncSideRecord, paired_code: PairedCode | None
) -> tuple[str, ...]:
    """The rule IDs this sync's memory validation reported instead of refusing (MIK-R198 rule 7).

    Two bases and no leaf publication make the validator report what a publication would refuse; the
    port hands that refusal back to the route, so the report has to be asked for separately or it is
    dropped. A validator that cannot answer, or a build without the channel, names no debt rather than
    inventing one.
    """

    if paired_code is None or not paired_code.commit:
        return ()
    validator = worktree_services().knowledge_validation
    reports = getattr(validator, "reports", None)
    if reports is None:
        return ()
    return reports(
        memory_repository=repository,
        candidate_tree=candidate_tree,
        bases=(side.preSyncHead, side.sourceCommit),
        code_repository=paired_code.repository,
        code_commit=paired_code.commit,
    )


def validate_memory_fast_forward(
    side: SyncSideRecord, paired_code: PairedCode | None
) -> tuple[str, ...]:
    """Judge a fast-forward's incoming tree before the sync moves any ref (MIK-R61 rule 4).

    A fast-forward adopts its incoming tree as it is, so an incoming converted tree is run
    through the validator first, with the call the merge route uses after a merge, the
    leaf's own pre-sync head as the base, and the settled code side of the same sync.
    Plans that adopt nothing never reach here. A refusal moves no ref: the violation is
    on the source line, and the way on is repairing that line and syncing again.
    """

    repository = Path(side.repository)
    try:
        converted = has_layout_marker(repository, side.sourceCommit)
    except LayoutProbeError as error:
        raise SyncFastForwardValidationError(
            "the knowledge validator (MIK-R22) cannot read the incoming memory tree "
            f"{side.sourceCommit} of {side.sourceBranch}: {error}; the fast-forward is "
            "refused and no ref moved"
        ) from error
    if not converted:
        return ()
    incoming = run_git(repository, ["rev-parse", "--verify", f"{side.sourceCommit}^{{tree}}"])
    if incoming.returncode != 0:
        raise SyncFastForwardValidationError(
            "the knowledge validator (MIK-R22) cannot read the incoming memory tree of "
            f"{side.sourceBranch} at {side.sourceCommit} "
            f"({incoming.stderr.strip() or incoming.stdout.strip() or 'unreadable tree'}); "
            "the fast-forward is refused and no ref moved"
        )
    refusal = memory_commit_refusal(
        memory_repository=repository,
        candidate_tree=incoming.stdout.strip(),
        bases=(side.preSyncHead, side.sourceCommit),
        paired_code=paired_code,
    )
    if refusal is not None:
        raise SyncFastForwardValidationError(
            f"the incoming memory tree of {side.sourceBranch} at {side.sourceCommit} fails "
            f"the knowledge validator (MIK-R22): {refusal} The violation is on the source "
            "line: repair that line and sync again; the leaf's memory ref has not moved."
        )
    return _reported_repair_debt(repository, incoming.stdout.strip(), side, paired_code)


def _continue_memory_merge(
    side: SyncSideRecord, paired_code: PairedCode | None
) -> SideMergeOutcome:
    """Settle the memory merge: commit it when nothing is unmerged, else hand it to the agent.

    Knowledge is text. A merge with a converted side has already had its ``knowledge/`` and
    ``onboarding/`` paths merged structurally (:func:`_apply_knowledge_merge`), so whatever is still
    unmerged here is an item both sides authored differently, or a file outside those roots, and is
    the agent's to resolve and ``continue``. The staged tree is validated (MIK-R22) before it is
    committed.
    """

    _require_active_merge(side)
    _restore_open_memory_history(side)
    _remove_memory_cache_from_index(side)
    conflicts = content_conflicts(side)
    if ".gitignore" in conflicts:
        settle_generated_briefs_ignore(Path(side.worktree), side.preSyncHead, side.sourceCommit)
        conflicts = content_conflicts(side)
    if conflicts:
        return SideMergeOutcome(state="resolution-required", conflicts=conflicts)
    validate_staged_resolution(side)
    head = _finish_staged_memory_merge(side, paired_code)
    return SideMergeOutcome(
        state="completed",
        conflicts=(),
        message=head,
        repair_debt=staged_merge_repair_debt(side, paired_code),
    )


def _has_crossing_conflict_key(value: object) -> bool:
    if isinstance(value, dict):
        return "crossing-conflict" in value or any(
            _has_crossing_conflict_key(item) for item in value.values()
        )
    if isinstance(value, list):
        return any(_has_crossing_conflict_key(item) for item in value)
    return False


def _committed_memory_conflict_detail(side: SyncSideRecord, commit: str) -> str:
    """Detect conflict markers, ``crossing-conflict`` entries, or open crossing history in ``commit``."""

    worktree = Path(side.worktree)
    problems = list(_merge_diff_findings(side, target=commit, conflict_markers_only=True))
    touched: set[str] = set()
    for parent in (side.preSyncHead, side.sourceCommit):
        listed = run_git(
            worktree,
            [
                "diff",
                "--name-only",
                "--diff-filter=AM",
                "-z",
                parent,
                commit,
                "--",
                "knowledge",
                "onboarding",
            ],
        )
        if listed.returncode != 0:
            raise SyncGitProofError(
                listed.stderr.strip() or "could not inspect committed memory merge paths"
            )
        touched.update(entry for entry in listed.stdout.split("\0") if entry.endswith(".json"))
    for path in sorted(touched):
        blob = run_git_bytes(worktree, ["show", f"{commit}:{path}"])
        if blob.returncode != 0:
            raise SyncGitProofError(f"could not read committed memory blob {path}")
        raw = blob.stdout
        if b"crossing-conflict" not in raw and not _CROSSING_HISTORY.fullmatch(path):
            continue
        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError):
            if b"crossing-conflict" in raw:
                problems.append(f"{path}: unresolved crossing-conflict marker in unreadable JSON")
            continue
        if _has_crossing_conflict_key(document):
            problems.append(f"{path}: unresolved crossing-conflict marker")
        if (
            _CROSSING_HISTORY.fullmatch(path)
            and isinstance(document, dict)
            and document.get("closed") is False
            and run_git(worktree, ["cat-file", "-e", f"{side.preSyncHead}:{path}"]).returncode != 0
            and run_git(worktree, ["cat-file", "-e", f"{side.sourceCommit}:{path}"]).returncode != 0
        ):
            problems.append(f"{path}: crossing history remains open (closed=false)")
    return "\n".join(problems)


def _observe_committed_memory_merge(
    side: SyncSideRecord, commit: str, paired_code: PairedCode | None
) -> tuple[bool, bool, str, str | None]:
    """Observe tracked ledger, conflict/crossing markers, and validator refusal on ``commit``."""

    worktree = Path(side.worktree)
    tracked = run_git(worktree, ["ls-tree", "--name-only", commit, "--", "memory.md"])
    if tracked.returncode != 0:
        raise SyncGitProofError("could not inspect committed memory merge for tracked memory.md")
    conflict_detail = _committed_memory_conflict_detail(side, commit)
    committed_tree = _require_sync_git(worktree, ["rev-parse", "--verify", f"{commit}^{{tree}}"])
    validator_refusal = memory_commit_refusal(
        memory_repository=worktree,
        candidate_tree=committed_tree,
        bases=(side.preSyncHead, side.sourceCommit),
        paired_code=paired_code,
    )
    return (
        bool(tracked.stdout.strip()),
        bool(conflict_detail),
        conflict_detail,
        validator_refusal,
    )


@dataclass(frozen=True)
class _AdoptedMergeCheckFacts:
    """Observed provenance and validator diagnostics for an already-committed sync head."""

    commit: str
    conflict_detail: str = ""
    validator_refusal: str | None = None
    code_check_detail: str = ""


def _raise_adopted_merge_refusal(
    admission: AdoptedMergeAdmission,
    side: SyncSideRecord,
    facts: _AdoptedMergeCheckFacts,
) -> None:
    if admission is AdoptedMergeAdmission.REFUSE_PARENT_MISMATCH:
        raise SyncGitProofError(
            f"{side.side} committed head {facts.commit} does not match the admitted {side.plan} shape"
        )
    if admission is AdoptedMergeAdmission.REFUSE_MEMORY_TRACKED_LEDGER:
        raise SyncGitProofError(
            f"committed memory merge {facts.commit} tracks derived memory.md; index cleanup cannot "
            "repair an already-committed merge; cancel the sync with resolution_action='cancel'"
        )
    if admission is AdoptedMergeAdmission.REFUSE_MEMORY_CONFLICT_MARKERS:
        if facts.validator_refusal is not None:
            raise SyncKnowledgeValidationError(
                f"committed memory merge {facts.commit} contains unresolved conflict markers or "
                f"open crossing history ({facts.conflict_detail}); index cleanup cannot repair an "
                f"already-committed merge: {facts.validator_refusal}"
            )
        raise SyncGitProofError(
            f"committed memory merge {facts.commit} contains unresolved conflict markers or open "
            f"crossing history ({facts.conflict_detail}); index cleanup cannot repair an "
            "already-committed merge; cancel the sync with resolution_action='cancel'"
        )
    if admission is AdoptedMergeAdmission.REFUSE_MEMORY_VALIDATION:
        raise SyncKnowledgeValidationError(
            f"committed memory merge {facts.commit} fails the knowledge validator (MIK-R22); "
            f"index cleanup cannot repair an already-committed merge: {facts.validator_refusal}"
        )
    if admission is AdoptedMergeAdmission.REFUSE_CODE_COMMIT_CHECK:
        raise SyncGitProofError(
            f"committed code merge {facts.commit} lacks verified Commit-Check-Pass provenance and "
            f"failed the repository commit check: {facts.code_check_detail}"
        )


def validate_adopted_side_merge(side: SyncSideRecord, paired_code: PairedCode | None) -> None:
    """Validate an already-committed sync head before adopting it or clearing ``validationRefusal``."""

    current = head_commit(Path(side.worktree))
    parents_match = exact_created_head(side, current)
    tracked_ledger = False
    conflict_markers = False
    conflict_detail = ""
    validator_refusal: str | None = None
    hooks_runnable = False
    code_check_verified = True
    code_check_detail = ""

    if parents_match and side.side == "memory" and side.plan == "fast-forward":
        validate_memory_fast_forward(side, paired_code)
    elif parents_match and side.side == "memory" and side.plan == "merge":
        tracked_ledger, conflict_markers, conflict_detail, validator_refusal = (
            _observe_committed_memory_merge(side, current, paired_code)
        )
    elif parents_match and side.side == "code" and side.plan == "merge":
        hooks_runnable, code_check_verified, code_check_detail = verify_committed_code_merge_check(
            side, current
        )

    admission = evaluate_adopted_merge_admission(
        AdoptedMergeObservation(
            side=sync_side_kind_from_str(side.side),
            plan=sync_plan_kind_from_str(side.plan),
            parents_match_admitted=parents_match,
            memory_validator_passed=validator_refusal is None,
            memory_has_tracked_ledger=tracked_ledger,
            memory_has_conflict_markers=conflict_markers,
            code_commit_check_verified=code_check_verified,
            hooks_runnable=hooks_runnable,
        )
    )
    if admission is not AdoptedMergeAdmission.ADMIT_COMPLETED:
        _raise_adopted_merge_refusal(
            admission,
            side,
            _AdoptedMergeCheckFacts(
                commit=current,
                conflict_detail=conflict_detail,
                validator_refusal=validator_refusal,
                code_check_detail=code_check_detail,
            ),
        )
    if side.side == "memory" and side.plan == "merge":
        _clear_memory_history_close(side)
        _refresh_memory_cache(side)


def _side_merge_command(side: SyncSideRecord, *, memory_merge: bool) -> list[str]:
    """Build an explicit Git merge command immune to user merge.ff / merge.commit config."""

    if side.plan == "fast-forward":
        return ["merge", "--ff-only", side.sourceCommit]
    if memory_merge:
        return [
            "-c",
            "merge.ff=true",
            "merge",
            "--no-ff",
            "--no-commit",
            "--no-edit",
            side.sourceCommit,
        ]
    return [
        "-c",
        "merge.ff=true",
        "-c",
        "merge.commit=yes",
        "merge",
        "--no-ff",
        "--commit",
        "--no-edit",
        side.sourceCommit,
    ]


def _existing_side_merge(
    side: SyncSideRecord, paired_code: PairedCode | None
) -> SideMergeOutcome | None:
    """Resume only the admitted merge or its exact validated completed output."""
    worktree = Path(side.worktree)
    if merge_head(worktree) is not None:
        _require_active_merge(side)
        if side.side == "memory" and side.plan == "merge":
            return _continue_memory_merge(side, paired_code)
        return SideMergeOutcome(state="resolution-required", conflicts=unmerged_paths(worktree))
    if side_merge_completed(side):
        validate_adopted_side_merge(side, paired_code)
        debt = (
            staged_merge_repair_debt(side, paired_code)
            if side.side == "memory" and side.plan in {"fast-forward", "merge"}
            else ()
        )
        return SideMergeOutcome(state="completed", message=head_commit(worktree), repair_debt=debt)
    return None


def start_side_merge(
    side: SyncSideRecord,
    *,
    paired_code: PairedCode | None = None,
    crossing_owner: tuple[Literal["leaf", "master"], str] | None = None,
) -> SideMergeOutcome:
    """Attempt the pinned merge; only genuine content conflicts require resolution.

    ``paired_code`` is the code commit the memory merge is paired with (the code side's result):
    the knowledge validator checks the merged memory tree against it (MIK-R22 rule 8).
    ``crossing_owner`` names who performs the sync (the leaf, or the master line's task): a memory
    merge with a converted side has its knowledge paths merged structurally (MIK-R24 rule 8 step 3,
    in every managed sync by MIK-R26 rule 2), and a conflicted record's row is that owner's.
    """

    worktree = Path(side.worktree)
    require_side_checkout(side)
    existing = _existing_side_merge(side, paired_code)
    if existing is not None:
        return existing
    if head_commit(worktree) != side.preSyncHead:
        raise SyncGitProofError(f"{side.side} work branch moved after sync admission")
    if git_status(side):
        raise SyncGitProofError(f"{side.side} sync requires a clean worktree before merging")
    discard_memory_cache_changes(side)
    memory_merge = side.side == "memory" and side.plan == "merge"
    knowledge = _knowledge_merge(side, paired_code, crossing_owner, memory_merge=memory_merge)
    # A memory merge stops before committing so the structural merge and the validator see it staged.
    result = run_git(worktree, _side_merge_command(side, memory_merge=memory_merge))
    if knowledge is not None:
        return _apply_knowledge_merge(
            side, knowledge, result, paired_code, crossing_owner=crossing_owner
        )
    if result.returncode == 0:
        if memory_merge:
            return _continue_memory_merge(side, paired_code)
        result_head = head_commit(worktree)
        if not exact_created_head(side, result_head):
            raise SyncGitProofError(f"{side.side} merge did not create the exact admitted head")
        _refresh_memory_cache(side)
        return SideMergeOutcome(state="completed", message=result_head)
    conflicts = unmerged_paths(worktree)
    if result.returncode == 1 and merge_head(worktree) == side.sourceCommit and conflicts:
        if memory_merge:
            return _continue_memory_merge(side, paired_code)
        return SideMergeOutcome(
            state="resolution-required",
            conflicts=conflicts,
            message=(result.stderr or result.stdout).strip(),
        )
    raise SyncGitProofError(
        (result.stderr or result.stdout).strip() or f"{side.side} source merge failed"
    )


def _needs_crossing_report(plan: CrossingPlanView) -> bool:
    """Whether the structural plan leaves something for the curator to read.

    An item for the curator, a converted side, a renumbered reference, a kept
    evidence line, or a skipped card (MIK-R66 rules 7-9): every nonzero alignment
    diagnostic persists a report, even with no conflict.
    """

    alignment = plan.report.get("alignment") or {}
    return bool(
        plan.conflict_versions
        or plan.report.get("converted")
        or alignment.get("renumberedReferences")
        or alignment.get("evidenceLinesKept")
        or alignment.get("skippedCards")
    )


def _apply_knowledge_merge(
    side: SyncSideRecord,
    plan: CrossingPlanView,
    result: subprocess.CompletedProcess[str],
    paired_code: PairedCode | None,
    *,
    crossing_owner: tuple[Literal["leaf", "master"], str] | None = None,
) -> SideMergeOutcome:
    """Replace the started merge's knowledge and onboarding paths with the structural plan.

    The report is written when the merge leaves something to read: an item for the curator, or a
    side it converted (a crossing). A clean merge of converted lines writes none, unless the
    reference alignment left diagnostics (MIK-R66 rules 7-9): renumbered references, kept
    evidence lines, or skipped cards are reported too.
    """

    worktree = Path(side.worktree)
    if result.returncode not in {0, 1} or merge_head(worktree) != side.sourceCommit:
        raise SyncGitProofError(
            (result.stderr or result.stdout).strip() or "memory knowledge merge failed"
        )
    report = ""
    history_owner = ""
    try:
        apply_crossing(worktree, plan)
        if crossing_owner and crossing_owner[0] == "master" and content_conflicts(side):
            history_owner = open_crossing_history(worktree, plan)
        if history_owner or _needs_crossing_report(plan):
            report = write_crossing_report(
                worktree, side.preSyncHead, side.sourceCommit, plan
            ).as_posix()
    except CrossingSyncError as error:
        raise SyncGitProofError(str(error)) from error
    outcome = _continue_memory_merge(side, paired_code)
    return replace(outcome, crossing_report=report, crossing_history_owner=history_owner)


def _knowledge_merge(
    side: SyncSideRecord,
    paired_code: PairedCode | None,
    owner: tuple[Literal["leaf", "master"], str] | None,
    *,
    memory_merge: bool,
) -> CrossingPlanView | None:
    """The structural plan of a memory merge with a converted side, or ``None`` for a plain merge.

    MIK-R24 rule 8 step 3 in every managed sync (MIK-R26 rule 2): three converted trees merge as
    they are, and a crossing converts its unconverted trees first. Only three unconverted trees are
    left to Git. It runs before Git touches the worktree, so a failing step leaves the line
    unchanged.
    """

    if not memory_merge:
        return None
    worktree = Path(side.worktree)
    try:
        base = merge_base(worktree, side.preSyncHead, side.sourceCommit)
        if merge_structure(worktree, base, side.preSyncHead, side.sourceCommit) == "plain":
            return None
        if owner is None:
            raise CrossingSyncError(
                "crossing sync step 'markers' failed: the sync names no leaf or master owner"
            )
        return crossing_plan(
            worktree,
            (base, side.preSyncHead, side.sourceCommit),
            paired_code=paired_code,
            owner=owner,
        )
    except CrossingSyncError as error:
        raise SyncGitProofError(str(error)) from error


def _restore_open_memory_history(side: SyncSideRecord) -> None:
    try:
        restore_crossing_history(Path(side.worktree), (side.preSyncHead, side.sourceCommit))
    except (OSError, CrossingSyncError) as error:
        raise SyncGitProofError(str(error)) from error


def _clear_memory_history_close(side: SyncSideRecord) -> None:
    if side.side != "memory":
        return
    try:
        clear_crossing_history_close(Path(side.worktree), (side.preSyncHead, side.sourceCommit))
    except (OSError, CrossingSyncError) as error:
        raise SyncGitProofError(str(error)) from error


def _finish_staged_memory_merge(side: SyncSideRecord, paired_code: PairedCode | None) -> str:
    """Publish one ordinary memory merge with exact parents and no cache in its tree.

    The staged tree is validated first against both parents (MIK-R22 rule 8); a refused merge is
    left staged for the agent to repair and continue.
    """

    worktree = Path(side.worktree)
    _require_active_merge(side)
    prepare_memory_cache(worktree)
    _require_sync_git(worktree, ["add", "--", ".gitignore"])
    try:
        with close_crossing_history(worktree, (side.preSyncHead, side.sourceCommit)):
            _commit_staged_memory_merge(side, paired_code, worktree)
    except CrossingSyncError as error:
        raise SyncGitProofError(str(error)) from error
    result_head = head_commit(worktree)
    if not exact_created_head(side, result_head):
        raise SyncGitProofError("memory merge commit does not have the pinned parents")
    _refresh_memory_cache(side)
    return result_head


def _commit_staged_memory_merge(
    side: SyncSideRecord, paired_code: PairedCode | None, worktree: Path
) -> None:
    ignore = worktree / ".gitignore"
    previous_ignore = _briefs_ignore_before_memory_commit(side, worktree, ignore)
    try:
        if previous_ignore is not None:
            prepared = with_briefs_ignore(previous_ignore.decode("utf-8")).encode("utf-8")
            atomic_write_bytes(ignore, prepared)
            _require_sync_git(worktree, ["add", "--", ".gitignore"])
        _validate_and_commit_memory_merge(side, paired_code, worktree)
    except BaseException:
        # Leave a refused merge staged for repair with its original ignore preparation.
        if previous_ignore is not None and merge_head(worktree) is not None:
            atomic_write_bytes(ignore, previous_ignore)
            _require_sync_git(worktree, ["add", "--", ".gitignore"])
        raise


def _briefs_ignore_before_memory_commit(
    side: SyncSideRecord, worktree: Path, ignore: Path
) -> bytes | None:
    if side.temporary or not (worktree / LAYOUT_MARKER_PATH).is_file():
        return None
    previous = ignore.read_bytes()
    text = previous.decode("utf-8")
    if with_briefs_ignore(text) == text:
        return None
    changed_paths = _require_sync_git(
        worktree, ["diff", "--cached", "--name-only", side.preSyncHead, *_content_pathspec(side)]
    )
    return previous if changed_paths else None


def _validate_and_commit_memory_merge(
    side: SyncSideRecord, paired_code: PairedCode | None, worktree: Path
) -> None:
    refusal = memory_commit_refusal(
        memory_repository=worktree,
        candidate_tree=_require_sync_git(worktree, ["write-tree"]),
        bases=(side.preSyncHead, side.sourceCommit),
        paired_code=paired_code,
    )
    if refusal is not None:
        raise SyncKnowledgeValidationError(refusal)
    _commit_staged_merge(worktree)


def _commit_staged_merge(worktree: Path) -> None:
    """Identify a commit-command failure separately from validation of its input and output.

    L29-R8 Condition 2: stamps ``Commit-Check-Pass`` iff the memory repository has a runnable
    pre-commit hook (writing no stamp when none exists) and rewinds if the hook mutates the tree.
    """
    expected_tree = _require_sync_git(worktree, ["write-tree"])
    git_dir = Path(_require_sync_git(worktree, ["rev-parse", "--absolute-git-dir"]))
    merge_msg_path = git_dir / "MERGE_MSG"
    merge_msg_bytes = merge_msg_path.read_bytes() if merge_msg_path.is_file() else None
    pre_head = head_commit(worktree)
    sequencer = snapshot_merge_sequencer(git_dir)
    commit_args, stamped = sync_merge_commit_args(
        worktree,
        expected_tree,
        fallback_message="Merge synced memory branch",
        merge_msg_bytes=merge_msg_bytes,
    )
    try:
        _require_sync_git(worktree, commit_args)
    except SyncGitProofError as error:
        raise SyncMergeCommitError(str(error)) from error
    if stamped:
        committed_tree = _require_sync_git(worktree, ["rev-parse", "--verify", "HEAD^{tree}"])
        if committed_tree != expected_tree:
            _require_sync_git(worktree, ["reset", "--soft", pre_head])
            _require_sync_git(worktree, ["read-tree", expected_tree])
            for name, payload in sequencer.items():
                atomic_write_bytes(git_dir / name, payload)
            raise SyncMergeCommitError(
                "memory merge commit hook modified the staged tree; nothing was published"
            )


def staged_merge_repair_debt(
    side: SyncSideRecord, paired_code: PairedCode | None
) -> tuple[str, ...]:
    """The debt the committed memory merge carries: the validator's reports at its own tree."""

    worktree = Path(side.worktree)
    tree = run_git(worktree, ["rev-parse", "--verify", "HEAD^{tree}"])
    if tree.returncode != 0:
        return ()
    return _reported_repair_debt(worktree, tree.stdout.strip(), side, paired_code)


def continue_side_merge(side: SyncSideRecord, *, paired_code: PairedCode | None = None) -> str:
    """Validate a staged agent resolution and commit the exact retained merge."""

    worktree = Path(side.worktree)
    require_side_checkout(side)
    if merge_head(worktree) is None:
        if not exact_created_head(side, head_commit(worktree)):
            raise SyncGitProofError(
                f"{side.side} merge state disappeared without an operation-owned commit"
            )
        validate_adopted_side_merge(side, paired_code)
        return head_commit(worktree)
    _require_active_merge(side)
    if side.side == "memory":
        _restore_open_memory_history(side)
    validate_staged_resolution(side)
    if side.side == "memory":
        _remove_memory_cache_from_index(side)
        return _finish_staged_memory_merge(side, paired_code)
    return commit_bounded_code_merge(side)


def validate_staged_resolution(side: SyncSideRecord) -> None:
    """Check the staged merge against both pinned parents, excluding the memory cache."""

    worktree = Path(side.worktree)
    require_side_checkout(side)
    _require_active_merge(side)
    conflicts = content_conflicts(side)
    if conflicts:
        raise SyncGitProofError(
            f"{side.side} resolution still has unmerged paths: {', '.join(conflicts[:30])}"
        )
    unstaged = run_git(worktree, ["diff", "--quiet", *_content_pathspec(side)])
    if unstaged.returncode != 0:
        raise SyncGitProofError(f"{side.side} resolution has unstaged changes")
    findings = _staged_merge_findings(side)
    if findings:
        raise SyncGitProofError("\n".join(findings))


def _abort_failure(
    side: SyncSideRecord, aborted: subprocess.CompletedProcess[str]
) -> SyncGitProofError:
    """The refusal of a merge abort that did not restore the head, naming Git's own reason."""

    detail = (aborted.stderr or aborted.stdout).strip()
    suffix = f": {detail}" if detail else ""
    return SyncGitProofError(f"{side.side} exact merge abort did not restore its head{suffix}")


def rollback_side(side: SyncSideRecord) -> None:
    """Restore one side only when live history proves the exact sync-owned delta."""

    ensure_temporary_worktree(side)
    worktree = Path(side.worktree)
    current = head_commit(worktree)
    current_merge = merge_head(worktree)
    if current_merge is not None:
        if current != side.preSyncHead or current_merge != side.sourceCommit:
            raise SyncGitProofError(f"{side.side} active merge is outside sync authority")
        # The memory merge removed a tracked cache from the index (_continue_memory_merge); put the
        # derived path back to HEAD first, or `git merge --abort` meets it as an untracked file and
        # refuses (L37: cancel after a memory conflict on a line that still tracks memory.md).
        discard_memory_cache_changes(side)
        aborted = run_git(worktree, ["merge", "--abort"])
        if aborted.returncode != 0 or head_commit(worktree) != side.preSyncHead:
            raise _abort_failure(side, aborted)
    elif current != side.preSyncHead:
        if not exact_created_head(side, current):
            raise SyncGitProofError(
                f"{side.side} has later or unrelated commits; automatic rollback is unsafe"
            )
        if git_status(side):
            raise SyncGitProofError(f"{side.side} has post-sync work; automatic rollback is unsafe")
        discard_memory_cache_changes(side)
        reset = run_git(worktree, ["reset", "--hard", side.preSyncHead])
        if reset.returncode != 0:
            raise SyncGitProofError(reset.stderr.strip() or f"could not restore {side.side} head")
    if head_commit(worktree) != side.preSyncHead:
        raise SyncGitProofError(f"{side.side} rollback did not reach its pinned pre-sync head")
    if git_status(side):
        raise SyncGitProofError(
            f"{side.side} branch is restored but post-sync work remains for manual repair"
        )
    _clear_memory_history_close(side)
