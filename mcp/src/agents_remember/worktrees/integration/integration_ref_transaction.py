"""Exact named-ref preparation and compare-and-swap for integration landings."""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from agents_remember.kernel.git_command import run_git
from agents_remember.kernel.memory_attribution import (
    code_commit_exists,
)
from agents_remember.worktrees.direct_execution import open_direct_leaf_name
from agents_remember.worktrees.integration.integration_branch_authority import (
    branch_worktree_owners,
    integration_targets,
)
from agents_remember.worktrees.integration.integration_operation_authority import (
    require_authorized_integration_commits,
)
from agents_remember.worktrees.integration.integration_ref_state import (
    IntegrationCasFailureContext,
    IntegrationCasRecoveryFacts,
    classify_integration_cas_failure,
)
from agents_remember.worktrees.modules.args import WorktreeArgs
from agents_remember.worktrees.modules.git import (
    branch_commit,
    head_commit,
    require_ancestor,
    require_clean,
    require_git,
)
from agents_remember.worktrees.modules.git_text import _transport_safe_git_diagnostic
from agents_remember.worktrees.modules.landing_commit_check import (
    commit_check_fact,
    run_landing_commit_check,
)
from agents_remember.worktrees.worktree_contract import WorktreeContract


@dataclass(frozen=True)
class IntegrationSources:
    """One exact reading of both integration sources and their replay verdicts."""

    current_code_source: str
    current_memory_source: str
    code_replay_required: bool
    memory_replay_required: bool

    @property
    def replay_required(self) -> bool:
        return self.code_replay_required or self.memory_replay_required


class IntegrationRefRace(RuntimeError):
    """A named-ref compare-and-swap failed at the protected boundary."""

    def __init__(
        self,
        message: str,
        *,
        expected: dict[str, dict[str, str]],
        observed: dict[str, str],
        code_ref_landed: bool = False,
        recovery: IntegrationCasRecoveryFacts | None = None,
    ) -> None:
        super().__init__(message)
        self.expected = expected
        self.observed = observed
        self.code_ref_landed = code_ref_landed
        self.recovery = recovery

    def command_payload(self, *, operation: str, contract_path: Path) -> dict[str, object]:
        if self.recovery is not None:
            return self.recovery.command_payload(operation=operation, contract_path=contract_path)
        return {
            "state": "integration-ref-race",
            "summary": "a protected integration ref moved during the exact ref move",
            "detail": str(self),
            "codeRefLanded": self.code_ref_landed,
            "nextTool": operation,
            "nextArgs": {"contract_path": contract_path.as_posix()},
        }


class _RefUpdateFailure(Exception):
    """Internal carrier preserving Git exit status and stderr across bool-typed CAS wrappers."""

    def __init__(self, *, returncode: int, stderr: str) -> None:
        super().__init__(stderr)
        self.returncode = returncode
        self.stderr = stderr


_PREPARED_MOVE_AUTHORITY = object()


@dataclass(frozen=True)
class IntegratedCommits:
    """The accepted code and memory commits landed as one authority set."""

    code: str
    memory_content: str


@dataclass(frozen=True)
class IntegrationRefSnapshot:
    """The last reversible read of every exact ref before CAS movement."""

    code_branch: str
    code_before: str
    memory_branch: str = ""
    memory_before: str = ""
    _authority: object | None = None


@dataclass(frozen=True)
class LandingAdmission:
    """The route-specific facts one landing admits before it moves a protected ref.

    The final routes land the closeout candidate the contract records. The checkpoint route admits
    an *unfinished* master, which has no closeout cell: its output must equal the candidate its own
    live capture proved. Every other refusing read on this path is identical for both routes, so
    the difference lives here as data rather than as a second copy of the transaction.
    """

    checkpoint_candidate: IntegratedCommits | None = None


@dataclass(frozen=True)
class CheckoutRefresh:
    """One exact landed checkout transition recovered under immutable authority."""

    side: str
    old: str
    new: str


def _require_landing_commit_check(repo: Path, commit: str, *, side: str) -> None:
    """Prove the candidate passed the repository's commit check (MIK-R152 rule 8).

    The fact is the ``Commit-Check-Pass`` trailer the landing wrote on the commit
    itself: where it names this commit's tree, the integration knows the tree
    passed in the landing that wrote it. Where no such fact exists (a commit
    from before the check, a pull-request merge, a provisional direct-landing
    commit), the check runs here too, on the candidate tree in a scratch
    worktree; its refusal stops the master-line move.
    """

    body = require_git(repo, ["log", "-1", "--format=%B", commit])
    tree = require_git(repo, ["rev-parse", f"{commit}^{{tree}}"])
    fact = commit_check_fact(body)
    if fact is not None and fact[0] == tree:
        return
    work_parent = Path(tempfile.mkdtemp(prefix="landing-commit-check-"))
    work = work_parent / "candidate"
    added = run_git(repo, ["worktree", "add", "--detach", work.as_posix(), commit])
    if added.returncode != 0:
        shutil.rmtree(work_parent, ignore_errors=True)
        raise RuntimeError(
            f"integration cannot prove the {side} candidate: "
            f"{added.stderr.strip() or added.stdout.strip()}"
        )
    try:
        run_landing_commit_check(work, tree=tree)
        refused: BaseException | None = None
    except BaseException as error:
        refused = error
    removed = run_git(repo, ["worktree", "remove", "--force", work.as_posix()])
    shutil.rmtree(work_parent, ignore_errors=True)
    if removed.returncode != 0:
        raise RuntimeError(
            f"integration cannot remove its {side} commit-check worktree {work}: "
            f"{removed.stderr.strip() or removed.stdout.strip()}"
        )
    if refused is not None:
        raise refused


def prepare_integration_ref_move(
    contract: WorktreeContract,
    commits: IntegratedCommits,
    args: WorktreeArgs,
    sources: IntegrationSources,
    *,
    admission: LandingAdmission | None = None,
) -> IntegrationRefSnapshot:
    """Perform every refusing read before the lifecycle marks the move irreversible."""

    admitted = admission or LandingAdmission()
    _require_landing_output_authority(contract, args, commits, admitted)
    targets = {target.side: target for target in integration_targets(contract)}
    code_target = targets["code"]
    external = contract.memory_mode == "external"
    code_head_before = branch_commit(contract.code_repo_path, code_target.branch)
    if code_head_before != sources.current_code_source:
        raise RuntimeError("code integration source moved at the protected-ref boundary")
    if not require_ancestor(
        contract.code_repo_path,
        code_head_before,
        commits.code,
        what="current code branch against integrated code commit",
    ):
        raise RuntimeError(
            "integrated code commit is not a fast-forward from the current code branch"
        )

    memory_head_before = ""
    memory_target = targets.get("memory")
    if external:
        assert contract.memory_repo_path is not None
        assert memory_target is not None
        memory_head_before = branch_commit(contract.memory_repo_path, memory_target.branch)
        if memory_head_before != sources.current_memory_source:
            raise RuntimeError("memory integration source moved at the protected-ref boundary")
        if not require_ancestor(
            contract.memory_repo_path,
            memory_head_before,
            commits.memory_content,
            what="current memory branch against integrated memory commit",
        ):
            raise RuntimeError(
                "integrated memory commit is not a fast-forward from the current memory branch"
            )
        require_integrated_memory_ancestry(
            contract,
            commits,
            memory_source_commit=memory_head_before,
        )

    # MIK-R152 rule 8: the master line moves only to commits whose trees passed
    # the repository's commit check in the landing that wrote them. The landing's
    # own fact (the trailer on the commit) proves it; without one the check runs
    # here, and its refusal stops the move.
    #
    # When the protected ref already points at the candidate, that side moves no commit.
    # A fresh checkout lacks `dashboard/node_modules`, so rerunning its check there can
    # refuse a landing without judging any new tree on that side.
    if code_head_before != commits.code:
        _require_landing_commit_check(contract.code_repo_path, commits.code, side="code")
    if external:
        assert contract.memory_repo_path is not None
        if memory_head_before != commits.memory_content:
            _require_landing_commit_check(
                contract.memory_repo_path, commits.memory_content, side="memory"
            )

    _require_clean_branch_checkout(
        contract.code_repo_path, code_target.branch, code_head_before, contract=contract
    )
    if external:
        assert contract.memory_repo_path is not None
        assert memory_target is not None
        _require_clean_branch_checkout(
            contract.memory_repo_path,
            memory_target.branch,
            memory_head_before,
            exclude_paths=("memory.md",),
            contract=contract,
        )
    return IntegrationRefSnapshot(
        code_branch=code_target.branch,
        code_before=code_head_before,
        memory_branch=memory_target.branch if memory_target is not None else "",
        memory_before=memory_head_before,
        _authority=_PREPARED_MOVE_AUTHORITY,
    )


def _execute_cas(
    repo: Path,
    branch: str,
    expected: str,
    target: str,
) -> tuple[bool, str | None]:
    try:
        updated = _compare_and_swap_ref(
            repo,
            branch,
            expected,
            target,
            authority=_PREPARED_MOVE_AUTHORITY,
        )
    except _RefUpdateFailure as failure:
        return False, failure.stderr
    return updated, None


def _try_refresh_code_checkout(
    contract: WorktreeContract,
    snapshot: IntegrationRefSnapshot,
    commits: IntegratedCommits,
) -> tuple[bool, RuntimeError | None]:
    try:
        refresh_owned_checkout(
            contract.code_repo_path,
            snapshot.code_branch,
            CheckoutRefresh("code", snapshot.code_before, commits.code),
            authority=_PREPARED_MOVE_AUTHORITY,
        )
    except RuntimeError as error:
        text = str(error)
        if "contains unrelated changes" in text or "contains untracked files" in text:
            return False, error
        raise
    return True, None


def merge_integrated_commits(
    contract: WorktreeContract,
    commits: IntegratedCommits,
    snapshot: IntegrationRefSnapshot,
) -> None:
    """CAS the already-validated named refs; refresh owned code checkout before memory CAS."""

    if snapshot._authority is not _PREPARED_MOVE_AUTHORITY:
        raise RuntimeError(
            "protected-ref movement requires the plane-prepared integration capability"
        )
    code_ok, code_git_error = _execute_cas(
        contract.code_repo_path,
        snapshot.code_branch,
        snapshot.code_before,
        commits.code,
    )
    if not code_ok:
        facts = classify_integration_cas_failure(
            IntegrationCasFailureContext(
                failed_side="code",
                code_repo=contract.code_repo_path,
                code_branch=snapshot.code_branch,
                code_before=snapshot.code_before,
                code_intended=commits.code,
                code_ref_landed=False,
                code_checkout_refreshed=False,
                git_error=code_git_error,
            )
        )
        raise IntegrationRefRace(
            facts.message(),
            expected=facts.expected,
            observed={},
            code_ref_landed=False,
            recovery=facts,
        )
    code_refreshed, code_refresh_error = _try_refresh_code_checkout(contract, snapshot, commits)
    if contract.memory_mode != "external":
        if code_refresh_error is not None:
            raise code_refresh_error
        return

    assert contract.memory_repo_path is not None
    memory_ok, memory_git_error = _execute_cas(
        contract.memory_repo_path,
        snapshot.memory_branch,
        snapshot.memory_before,
        commits.memory_content,
    )
    if not memory_ok:
        facts = classify_integration_cas_failure(
            IntegrationCasFailureContext(
                failed_side="memory",
                code_repo=contract.code_repo_path,
                code_branch=snapshot.code_branch,
                code_before=snapshot.code_before,
                code_intended=commits.code,
                memory_repo=contract.memory_repo_path,
                memory_branch=snapshot.memory_branch,
                memory_before=snapshot.memory_before,
                memory_intended=commits.memory_content,
                code_ref_landed=True,
                code_checkout_refreshed=code_refreshed,
                git_error=memory_git_error,
                code_checkout_refresh_error=(
                    str(code_refresh_error) if code_refresh_error is not None else None
                ),
            )
        )
        raise IntegrationRefRace(
            facts.message(),
            expected=facts.expected,
            observed={},
            code_ref_landed=True,
            recovery=facts,
        )
    refresh_owned_checkout(
        contract.memory_repo_path,
        snapshot.memory_branch,
        CheckoutRefresh("memory", snapshot.memory_before, commits.memory_content),
        authority=_PREPARED_MOVE_AUTHORITY,
    )
    if code_refresh_error is not None:
        raise code_refresh_error


def require_integrated_memory_ancestry(
    contract: WorktreeContract,
    commits: IntegratedCommits,
    *,
    memory_source_commit: str,
) -> None:
    """Prove the accepted objects and memory source ancestry without consulting a cache."""

    if contract.kind not in {"leaf", "series"}:
        raise RuntimeError("integrated memory requires a leaf or series contract")
    if contract.memory_repo_path is None:
        raise RuntimeError("integrated memory requires its repository")
    if not code_commit_exists(contract.code_repo_path, commits.code):
        raise RuntimeError("integrated code commit does not exist in its repository")
    if not require_ancestor(
        contract.memory_repo_path,
        memory_source_commit,
        commits.memory_content,
        what="memory source commit against integrated memory commit",
    ):
        raise RuntimeError("integrated memory commit is not based on the exact memory source")


def _require_landing_output_authority(
    contract: WorktreeContract,
    args: WorktreeArgs,
    commits: IntegratedCommits,
    admission: LandingAdmission,
) -> None:
    """Prove the commits about to land are the ones this route is entitled to land.

    The final routes land the closeout candidate recorded on the contract: that cell is a
    completion fact, and :func:`require_authorized_integration_commits` refuses a replay whose
    output is not it.

    The checkpoint route has no such cell -- an unfinished master was never closed out -- so its
    output is authorized by its own capture instead, which is re-proved against the live refs by
    :func:`~agents_remember.worktrees.series_closeout.publish_series_checkpoint_under_authority`
    immediately before this call. This function only refuses a landing whose output is not the
    candidate that was admitted, so the two halves cannot drift apart.
    """

    if admission.checkpoint_candidate is None:
        require_authorized_integration_commits(
            contract,
            args,
            code_commit=commits.code,
            memory_content_commit=commits.memory_content,
        )
        return
    if commits != admission.checkpoint_candidate:
        raise RuntimeError(
            "checkpoint landing output is not the exact candidate its live capture proved"
        )


def _compare_and_swap_ref(
    repo: Path,
    branch: str,
    expected: str,
    target: str,
    *,
    authority: object | None = None,
) -> bool:
    if authority is not _PREPARED_MOVE_AUTHORITY:
        raise RuntimeError("protected-ref compare-and-swap requires journaled authority")
    result = run_git(repo, ["update-ref", f"refs/heads/{branch}", target, expected])
    if result.returncode == 0:
        return True
    detail = _transport_safe_git_diagnostic(result.stderr.strip() or result.stdout.strip())
    raise _RefUpdateFailure(
        returncode=result.returncode,
        stderr=detail or f"git update-ref refs/heads/{branch} failed (rc {result.returncode})",
    )


def _diff_quiet_matches(checkout: Path, args: list[str], *, branch: str) -> bool:
    result = run_git(checkout, args)
    if result.returncode == 0:
        return True
    if result.returncode == 1 and not result.stderr.strip():
        return False
    detail = _transport_safe_git_diagnostic(result.stderr.strip())
    raise RuntimeError(
        f"protected ref {branch!r} checkout diff check failed (rc {result.returncode}"
        + (f": {detail}" if detail else "")
        + ")"
    )


def refresh_owned_checkout(
    repo: Path,
    branch: str,
    refresh: CheckoutRefresh,
    *,
    authority: object | None = None,
) -> None:
    if authority is not _PREPARED_MOVE_AUTHORITY:
        raise RuntimeError("protected checkout refresh requires journaled authority")
    old, new = refresh.old, refresh.new
    exclude_paths = ("memory.md",) if refresh.side == "memory" else ()
    if branch_commit(repo, branch) != new:
        raise RuntimeError("protected checkout refresh requires its named ref at the landed tip")
    paths = ["--", ".", *(f":(top,exclude){path}" for path in exclude_paths)]
    for checkout in branch_worktree_owners(repo, branch):
        untracked = run_git(checkout, ["ls-files", "--others", "--exclude-standard", *paths])
        if untracked.returncode != 0:
            detail = _transport_safe_git_diagnostic(untracked.stderr.strip())
            raise RuntimeError(
                f"protected ref {branch!r} checkout untracked-file check failed "
                f"(rc {untracked.returncode}" + (f": {detail}" if detail else "") + ")"
            )
        if untracked.stdout.strip():
            raise RuntimeError(
                f"protected ref {branch!r} landed, but its checkout contains untracked files"
            )
        worktree_at_new = _diff_quiet_matches(
            checkout, ["diff", "--quiet", new, *paths], branch=branch
        )
        index_at_new = _diff_quiet_matches(
            checkout, ["diff", "--cached", "--quiet", new, *paths], branch=branch
        )
        if worktree_at_new and index_at_new:
            continue
        worktree_at_old = _diff_quiet_matches(
            checkout, ["diff", "--quiet", old, *paths], branch=branch
        )
        index_at_old = _diff_quiet_matches(
            checkout, ["diff", "--cached", "--quiet", old, *paths], branch=branch
        )
        if not worktree_at_old or not index_at_old:
            raise RuntimeError(
                f"protected ref {branch!r} landed, but its checkout contains unrelated changes"
            )
        for path in exclude_paths:
            _reset_derived_path(checkout, old, path)
        require_git(checkout, ["read-tree", "--reset", "-u", new])


def _reset_derived_path(checkout: Path, old: str, path: str) -> None:
    """Discard only an excluded cache's local changes before Git refreshes content."""

    if require_git(checkout, ["ls-tree", "--name-only", old, "--", path]):
        require_git(checkout, ["restore", f"--source={old}", "--staged", "--worktree", "--", path])
        return
    require_git(checkout, ["rm", "--cached", "--force", "--ignore-unmatch", "--", path])
    cache = checkout / path
    if cache.is_file() or cache.is_symlink():
        cache.unlink()


def _require_clean_branch_checkout(
    repo: Path,
    branch: str,
    expected: str,
    *,
    exclude_paths: tuple[str, ...] = (),
    contract: WorktreeContract | None = None,
) -> None:
    for checkout in branch_worktree_owners(repo, branch):
        try:
            require_clean(
                checkout, f"protected ref {branch!r} checkout", exclude_paths=exclude_paths
            )
        except RuntimeError as error:
            leaf = open_direct_leaf_name(contract) if contract is not None else None
            if leaf is None:
                raise
            raise RuntimeError(
                f"{error}; the direct leaf {leaf} of this master has uncommitted "
                "changes in this checkout"
            ) from error
        if head_commit(checkout) != expected:
            raise RuntimeError(
                f"protected ref {branch!r} checkout is not at its expected named-ref tip"
            )
