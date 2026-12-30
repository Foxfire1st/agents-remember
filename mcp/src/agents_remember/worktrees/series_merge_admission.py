"""Which merges a master's spine admits, and the proof of each step between two landings.

Split out of ``series_closeout``: the chain proof there walks the spine; this module answers,
for one step, whether the history it adds is exactly official positions, sync-produced heads, a
landed leaf's own history, or a pull-request merge that published one recorded landing.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from agents_remember.kernel.coordination_context.models import (
    LANDING_WORKFLOW_LOCAL,
    LANDING_WORKFLOW_PULL_REQUEST,
)
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git,
)
from agents_remember.worktrees.modules.git import (
    local_branch_ref,
    require_ancestor,
    require_git,
    require_readable_commit,
)
from agents_remember.worktrees.publication_admission import (
    PublicationMergeUnreadable,
    landing_workflow,
    publication_merge_admitted,
    publication_ranges,
)
from agents_remember.worktrees.queue.closeout_queue import CloseoutQueueError
from agents_remember.worktrees.series_chain import (
    LandedLeafGeneration,
    partition_cutoff_prefix_indices,
)
from agents_remember.worktrees.worktree_contract import WorktreeContract

type _ChainItem = LandedLeafGeneration | WorktreeContract


def _item_contract(item: _ChainItem) -> WorktreeContract:
    return item.contract if isinstance(item, LandedLeafGeneration) else item


def _item_label(item: _ChainItem) -> str:
    return item.display_id if isinstance(item, LandedLeafGeneration) else item.leaf_id


def _leaf_points(ordered: Sequence[_ChainItem], *, side: str) -> tuple[list[str], list[str]]:
    """Each ordered leaf generation's landing and its recorded base on one side."""

    contracts = [_item_contract(item) for item in ordered]
    if side == "code":
        return (
            [leaf.integrated_code_commit for leaf in contracts],
            [leaf.code_base_commit for leaf in contracts],
        )
    return (
        [leaf.integrated_memory_content_commit for leaf in contracts],
        [leaf.memory_base_commit for leaf in contracts],
    )


@dataclass(frozen=True)
class _SpineStep:
    """One step on a series spine: the side it is proved on, what lands after it, and the master."""

    side: str
    step: str
    task_id: str


@dataclass(frozen=True)
class _MergeAdmission:
    """Which merges one spine side admits: only those a sync, a leaf or the parent line made.

    ``heads`` are the sync-produced heads the sync log records on this side; ``leaf_ranges`` are
    ``(leaf_id, base, integrated)`` per landed leaf, whose own history a merge may lie inside;
    ``positions`` are every official position (the recorded base and each reconciled parent
    position), which a merge from the parent line descends toward. ``legacy`` is true when some
    sync log entry has no recorded head: an entry written before this leaf cannot name the merge
    it produced, so a merge that is already an ancestor of a recorded landing or position stays
    silent (it predates verifiable history and later judgments covered its content), while a merge
    past every recorded point is still judged.
    """

    heads: tuple[str, ...]
    leaf_ranges: tuple[tuple[str, str, str], ...]
    positions: tuple[str, ...]
    legacy: bool
    authority_ranges: tuple[tuple[str, str, str], ...] = ()
    workflow: str = LANDING_WORKFLOW_LOCAL
    """The repository's landing workflow: ``local`` or ``pull-request``.

    ``local`` admits nothing new: this proof is exactly the one every master line had. ``pull-request``
    adds one admission below -- the merge that published a leaf's landing -- and only that merge.
    """
    cutoff_base: str = ""
    """Verified official base cutoff on this side when a checkpoint cutoff is active.

    When non-empty, legacy sync-log entries (without recorded produced heads) never excuse a
    merge commit that lies above ``cutoff_base``, preventing a later descendant leaf or position
    from hiding a forged merge introduced after the cutoff.
    """


def _merge_admission(
    series: WorktreeContract,
    ordered: Sequence[_ChainItem],
    *,
    side: str,
    cutoff_base: str = "",
) -> _MergeAdmission:
    """The merge admission for one spine side, from the chain's own sync evidence."""

    landings, bases = _leaf_points(ordered, side=side)
    positions = _landing_source_positions(series, ordered, side=side)
    key = "codeHeadTo" if side == "code" else "memoryHeadTo"
    heads: list[str] = []
    legacy = False
    for contract in (series, *(_item_contract(item) for item in ordered)):
        for entry in contract.sync_log:
            head = entry.get(key, "")
            if head:
                heads.append(head)
            else:
                legacy = True
    leaf_ranges = tuple(
        (label, base, landing)
        for item, base, landing in zip(ordered, bases, landings, strict=True)
        if (label := _item_label(item)) and base and landing
    )
    return _MergeAdmission(
        heads=tuple(heads),
        leaf_ranges=leaf_ranges,
        authority_ranges=publication_ranges(ordered, side),
        positions=positions,
        legacy=legacy,
        workflow=_landing_workflow(series),
        cutoff_base=cutoff_base,
    )


def _landing_workflow(series: WorktreeContract) -> str:
    """The landing workflow this series lands under.

    The value itself is read in ``publication_admission``; here it is converted into this proof's
    own refusal so an unreadable or invalid setting is named rather than quietly becoming ``local``
    (an unreadable setting refuses, never admits). A missing key still means ``local``, and that is
    the parser's, not this wrapper's.
    """

    try:
        return landing_workflow(series)
    except (OSError, ValueError) as error:
        raise CloseoutQueueError(
            "atomic-series-landing-workflow-invalid",
            f"atomic series {getattr(series, 'code_branch', '?')} cannot read its landing workflow "
            f"({error}); the landing is blocked until the repository's settings name one of "
            f"{LANDING_WORKFLOW_LOCAL!r} or {LANDING_WORKFLOW_PULL_REQUEST!r}",
        ) from error


def _publication_merge_admitted(
    repository: Path,
    merge: str,
    admission: _MergeAdmission,
    step: _SpineStep,
) -> bool:
    """Ask the publication rule about one merge, refusing an unreadable input in this proof's words.

    The rule and its git reading live in ``publication_admission``; this keeps
    the chain proof's evaluation order and its refusal text exactly where they were.
    """

    try:
        return publication_merge_admitted(
            repository,
            merge,
            workflow=admission.workflow,
            authority_ranges=admission.authority_ranges,
        )
    except PublicationMergeUnreadable as error:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"atomic series {step.side} ref {error}; the landing is blocked until the trees can "
            "be read",
        ) from error


def _chain_ancestry(
    repository: Path, ancestor: str, descendant: str, *, step: _SpineStep, what: str
) -> bool:
    """Ancestry inside the landing chain proof: rc 1 is a legitimate non-ancestor.

    Any other Git failure refuses as an unreadable input instead of passing as
    non-membership: a failed read never silently admits or condemns.
    """

    try:
        return require_ancestor(repository, ancestor, descendant, what=what)
    except RuntimeError as error:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"atomic series {step.side} ref cannot read its landing ancestry ({error}); "
            "the landing is blocked until the trees can be read",
        ) from error


def _filter_legacy_merges(
    repository: Path,
    candidates: list[str],
    admission: _MergeAdmission,
    step: _SpineStep,
) -> list[str]:
    """Keep legacy merges above the cutoff or past every recorded landing and position."""

    points = {position for position in admission.positions if position}
    points.update(landing for _leaf_id, _base, landing in admission.leaf_ranges if landing)
    kept: list[str] = []
    for merge in candidates:
        if admission.cutoff_base and not _chain_ancestry(
            repository, merge, admission.cutoff_base, step=step, what=f"the merge {merge}"
        ):
            kept.append(merge)
            continue
        if not any(
            _chain_ancestry(repository, merge, point, step=step, what=f"the merge {merge}")
            for point in points
        ):
            kept.append(merge)
    return kept


def _merge_is_admitted(
    repository: Path,
    merge: str,
    admission: _MergeAdmission,
    step: _SpineStep,
    *,
    step_positions: tuple[str, ...],
) -> bool:
    """Whether one merge commit is admitted by sync heads, publication shape, leaf, or step position."""

    if merge in admission.heads:
        return True
    if _publication_merge_admitted(repository, merge, admission, step):
        return True
    if _published_landing(repository, merge, admission, side=step.side) is not None:
        return True
    for _leaf_id, base, integrated in admission.leaf_ranges:
        # A leaf's own history is (base, integrated]: a merge equal to base predates the leaf and
        # must be admitted on its own (sync head, publication merge, or official position).
        if (
            merge != base
            and _chain_ancestry(repository, base, merge, step=step, what=f"the merge {merge}")
            and _chain_ancestry(repository, merge, integrated, step=step, what=f"the merge {merge}")
        ):
            return True
    return any(
        _chain_ancestry(repository, merge, position, step=step, what=f"the merge {merge}")
        for position in step_positions
        if position
    )


def _require_admitted_merges(
    repository: Path,
    earlier: str,
    later: str,
    admission: _MergeAdmission,
    step: _SpineStep,
) -> None:
    """Refuse a merge on the line that no sync, leaf history or parent line admits.

    The non-merge walk lists commits with ``--no-merges``, so a hand-made merge commit with
    content of its own used to pass: both parents admitted, the merge itself skipped. Every merge
    in the step is therefore listed too. A merge must be a head that a sync log entry records, lie
    inside a landed leaf's own history, or come from an official position inside this step. The
    refusal names each foreign merge.
    """

    if earlier == later:
        return
    try:
        listed = require_git(
            repository, ["rev-list", "--merges", "--full-history", later, "--not", earlier]
        )
    except (RuntimeError, subprocess.SubprocessError) as error:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"atomic series {step.side} ref cannot list its merges from {earlier} to {later} "
            f"({type(error).__name__}: {error}); the landing is blocked until the trees can be "
            "read",
        ) from error
    candidates = listed.split()
    if admission.legacy:
        candidates = _filter_legacy_merges(repository, candidates, admission, step)
    step_positions = _positions_inside_the_step(
        repository, earlier, later, set(admission.positions), step
    )
    foreign = [
        merge
        for merge in candidates
        if not _merge_is_admitted(repository, merge, admission, step, step_positions=step_positions)
    ]
    if foreign:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"master {step.task_id!r}: the series {step.side} line holds merges this proof "
            f"admits nowhere at {step.step}: {', '.join(foreign)}. A master line holds only leaf "
            "landings and its parent line; take the commit off the master branch and make the "
            "change in a leaf",
        )


def _proof_read(repository: Path, args: list[str], *, side: str, what: str) -> str:
    """One Git read of the chain proof; a failed read refuses by name and never admits."""

    try:
        return require_git(repository, args)
    except (RuntimeError, subprocess.SubprocessError) as error:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"atomic series {side} ref cannot read {what} ({type(error).__name__}: {error}); the "
            "landing is blocked until the trees can be read",
        ) from error


def _commit_tree(repository: Path, commit: str, *, side: str) -> str:
    return _proof_read(
        repository, ["rev-parse", f"{commit}^{{tree}}"], side=side, what=f"the tree of {commit}"
    ).strip()


def _published_landing(
    repository: Path, merge: str, admission: _MergeAdmission, *, side: str = "code"
) -> str | None:
    """The landed leaf commit a pull-request merge publishes exactly, or ``None``.

    The shape, from facts the chain already holds (no record of its own): exactly two parents; the
    second is the landed commit H of a leaf in the exact leaf landing chain; the first is the line's
    previous first-parent commit, which H descends from; and the merge's tree is H's tree, so the
    merge adds no content and no history beyond H. The leaf is found from the merge's own second
    parent, never from the step being proved.
    """

    landed = {landed for _leaf, _base, landed in admission.leaf_ranges if landed}
    parents = _proof_read(
        repository,
        ["rev-list", "--parents", "-n", "1", merge],
        side=side,
        what=f"the parents of {merge}",
    ).split()[1:]
    if len(parents) != 2 or parents[1] not in landed:
        return None
    first, published = parents
    if _commit_tree(repository, merge, side=side) != _commit_tree(repository, published, side=side):
        return None
    try:
        descends = require_ancestor(repository, first, published, what=f"the merge {merge}")
    except RuntimeError as error:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"atomic series {side} ref cannot read the ancestry of the merge {merge} ({error}); "
            "the landing is blocked until the trees can be read",
        ) from error
    return published if descends else None


def _publication_merge_admits(
    repository: Path,
    earlier: str,
    later: str,
    step: _SpineStep,
    merge_admission: _MergeAdmission,
) -> bool:
    """True only for a step whose end is a pull-request merge publishing one recorded landing.

    The step proof asks this before its ancestry refusal. Such a merge introduces no content and
    no history of its own; it only publishes the landing the leaf already recorded. Any deviation
    -- an extra parent, a different second parent, a tree of its own, or a first parent that is
    not the step's start -- falls through to the step's other checks and is refused.

    On a master line the step after a leaf's landing H ends at the merge that published H, so the
    step starts at H itself. A step that starts at the merge's first parent instead admits it only
    when that parent is the published leaf's recorded base, so the step adds exactly that leaf's
    own history.
    """

    published = _published_landing(repository, later, merge_admission, side=step.side)
    if published is None:
        return False
    if earlier == published:
        return True
    first = _proof_read(
        repository, ["rev-parse", f"{later}^1"], side=step.side, what=f"the first parent of {later}"
    ).strip()
    bases = {base for _leaf, base, landed in merge_admission.leaf_ranges if landed == published}
    return (
        earlier == first
        and first in bases
        and _chain_ancestry(
            repository, earlier, published, step=step, what=f"the published landing of {step.step}"
        )
    )


def _require_admitted_step(
    repository: Path,
    earlier: str,
    later: str,
    step: _SpineStep,
    merge_admission: _MergeAdmission,
) -> None:
    """Refuse a step that adds history beyond the earlier landing and the official positions.

    ``--no-merges`` is what makes a merge the reconciliation device rather than a loophole: a merge
    introduces no commit of its own, so only genuinely new non-merge history is refused. The merge
    commit itself is judged separately (:func:`_require_admitted_merges`), because
    a hand-made merge with content of its own passes the non-merge walk while both its parents are
    admitted.

    A published pull-request merge is admitted by exact shape before the ancestry refusal
    (:func:`_publication_merge_admits`); any deviation falls through to the checks below.

    The step's commits are ENUMERATED and each one is tested for membership in the recorded
    positions. They are never subtracted from the revision walk: ``--not <a position>`` removes
    every commit that position reaches, so a single recorded position descending from the step's own
    endpoint removed the whole step and the check passed vacuously -- which is how a genuinely
    foreign commit could be admitted. A position that reaches past the step can no longer erase it,
    and the position still admits the step it actually records.
    """

    if earlier == later:
        return
    if _publication_merge_admits(repository, earlier, later, step, merge_admission):
        return
    if not _chain_ancestry(
        repository,
        earlier,
        later,
        step=step,
        what=f"the step from {earlier} to {later}",
    ):
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"atomic series {step.side} ref does not carry {step.step} in the leaf landing order "
            f"({earlier} is not an ancestor of {later}); repair that landing record in the "
            "enclosure's series-contract.md or the ref, then retry closeout",
        )
    revision_args = [
        "rev-list",
        "--no-merges",
        "--full-history",
        later,
        "--not",
        earlier,
    ]
    if step.side == "memory":
        revision_args.extend(["--", ".", ":(top,exclude)memory.md"])
    admitted = set(merge_admission.positions)
    official = _positions_inside_the_step(repository, earlier, later, admitted, step)
    reached = _reached_by_the_official_positions(repository, earlier, official, step)
    listed = _proof_read(
        repository, revision_args, side=step.side, what=f"the commits of {step.step}"
    ).split()
    foreign = [commit for commit in listed if commit not in admitted and commit not in reached]
    if foreign:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"atomic series {step.side} ref adds history beyond the exact leaf landing chain and the "
            f"reconciled source line at {step.step}: {', '.join(foreign)}. Move those "
            "commits off the master line (or land them through a leaf), or record the official "
            "position they came from with worktree_sync, then retry closeout",
        )
    _require_admitted_merges(repository, earlier, later, merge_admission, step)


def _positions_inside_the_step(
    repository: Path,
    earlier: str,
    later: str,
    positions: set[str],
    step: _SpineStep,
) -> tuple[str, ...]:
    """The recorded positions INSIDE this step: reachable from its end and not from its start.

    A position past the step is deliberately excluded: such a position reaches the whole step and
    would erase a commit the step genuinely introduced. A position the start reaches (the start
    itself included) is excluded as well; the revision walk already removes everything it reaches.
    A position need not descend from the start: a line merged in from the side enters the step
    there, so the position admits exactly that line's history.

    "Admits the step it actually records" is why a position INSIDE the step admits its own ancestry
    too. The shape this rule names is one landing merged with an official position the contract
    itself synced with, and when that merge is the step's own endpoint the whole step IS that
    position's history: ``8dfc11b8`` on one real master line is exactly that merge -- its parents are
    the previous landing ``7db50f8f`` and the synced position ``8dd62345``, and every commit the step
    adds is reachable from ``8dd62345``. Admitting the position while refusing the line it introduced
    refused the very shape the rule exists to allow. The admission stays bounded to the positions
    this call was given: a position that merely descends FROM the step is not inside it, so it still
    cannot vacate a commit the step genuinely introduced. A position merged in from the side -- the
    default line's tip a repository-default sync recorded -- is inside the step
    though it does not descend from the step's start; its history is the line the step merged.
    """

    if not positions:
        return ()
    inside = set(
        _proof_read(
            repository,
            ["rev-list", "--full-history", later, "--not", earlier],
            side=step.side,
            what=f"the commits from {earlier} to {later}",
        ).split()
    )
    return tuple(position for position in sorted(positions) if position in inside)


def _reached_by_the_official_positions(
    repository: Path,
    earlier: str,
    official: tuple[str, ...],
    step: _SpineStep,
) -> frozenset[str]:
    """Every commit a position inside this step reaches beyond its start, in one walk."""

    if not official:
        return frozenset()
    return frozenset(
        _proof_read(
            repository,
            ["rev-list", "--full-history", *official, "--not", earlier],
            side=step.side,
            what="the history of the recorded positions",
        ).split()
    )


def _landing_source_positions(
    series: WorktreeContract,
    ordered: Sequence[_ChainItem],
    *,
    side: str,
) -> tuple[str, ...]:
    """Every official position the chain's own syncs reconciled with, and the recorded base.

    A sync is journaled on the contract it ran for, and that is not always the series contract: the
    master's own reconciliation writes its entry here, while a leaf whose base had to be advanced
    writes its entry on the leaf's contract -- which is the only place that position is recorded.
    Reading the series contract alone therefore hid a leaf-level sync from this check and refused a
    step to a base the leaf's own contract records as synced, so both are read here. The union is
    still bounded by the chain's own evidence: every contract named here is one of the ordered
    leaves this closeout already proved landed, so a position no contract ever synced with stays
    inadmissible. A repository-default sync keeps the base pair and records the default line's tip
    it reconciled with as ``codeSourceCommit``/``memorySourceCommit``; that tip
    is an official position too.
    """

    keys = (
        ("codeBaseTo", "codeSourceCommit")
        if side == "code"
        else ("memoryBaseTo", "memorySourceCommit")
    )
    base = series.code_base_commit if side == "code" else series.memory_base_commit
    positions = {base}
    for contract in (series, *(_item_contract(item) for item in ordered)):
        positions.update(entry.get(key, "") for entry in contract.sync_log for key in keys)
    return tuple(sorted(position for position in positions if position))


def _sync_entry_pairs(entry: dict[str, str]) -> tuple[tuple[str, str], ...]:
    """The pairs one sync-log entry records: from, to, and a repository-default sync's source.

    A repository-default sync keeps the base pair, so its from and to are equal; the default line's
    tips it reconciled with are its source pair. Other entries carry no source
    pair and answer empty cells there.
    """

    return (
        (entry.get("codeBaseFrom", ""), entry.get("memoryBaseFrom", "")),
        (entry.get("codeBaseTo", ""), entry.get("memoryBaseTo", "")),
        (entry.get("codeSourceCommit", ""), entry.get("memorySourceCommit", "")),
    )


@dataclass(frozen=True)
class _VerifiedCutoff:
    """Paired upstream-verified contract base cutoff B for checkpoint chain proofs (L97-R2)."""

    code_base: str
    memory_base: str

    def for_side(self, side: str) -> str:
        return self.code_base if side == "code" else self.memory_base


@dataclass(frozen=True)
class _CutoffPartition:
    """Validated joint ordered prefix split under a verified cutoff B (L97-R3)."""

    historical: tuple[_ChainItem, ...]
    pending: tuple[_ChainItem, ...]
    cutoff: _VerifiedCutoff

    @property
    def all_ordered(self) -> list[_ChainItem]:
        return [*self.historical, *self.pending]


def _probe_tracking_config_key(repo: Path, key: str, *, side: str) -> tuple[bool, str]:
    """Read one Git branch tracking config key, discriminating proven absence from errors.

    ``git config --get`` exits 1 with empty stdout and empty stderr only when the key is unset.
    Any other nonzero exit (corrupt config, unreadable repository, non-empty error output) is a
    Git read failure and surfaces directly rather than looking like absent tracking config.
    """

    result = run_git(
        repo,
        ["config", "--get", key],
        GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
    )
    if result.returncode == 0:
        return True, result.stdout.strip()
    if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
        return False, ""
    detail = (
        result.stderr or result.stdout or f"git config --get {key} rc {result.returncode}"
    ).strip()
    raise RuntimeError(
        f"the checkpoint cutoff proof cannot read {side} tracking config {key!r} ({detail}); "
        "the landing is blocked until Git configuration can be read"
    )


def _resolve_commit_ref_strict(repo: Path, ref_expr: str, *, side: str, what: str) -> str | None:
    """Resolve one commit ref without fetch: ``None`` only on plain missing ref (rc 1, quiet)."""

    result = run_git(
        repo,
        ["rev-parse", "--verify", "--quiet", ref_expr],
        GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
    )
    if result.returncode == 0:
        resolved = result.stdout.strip()
        if resolved:
            return resolved
    if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
        return None
    detail = (
        result.stderr or result.stdout or f"git rev-parse {ref_expr} rc {result.returncode}"
    ).strip()
    raise RuntimeError(
        f"the checkpoint cutoff proof cannot read {what} on {side} ({detail}); "
        "the landing is blocked until Git refs can be read"
    )


def _resolve_remote_tracking_ref(repo: Path, branch: str, *, side: str) -> str | None:
    """Resolve ``branch@{upstream}`` strictly to a ``refs/remotes/`` commit without fetch (L97-R2)."""

    sym = run_git(
        repo,
        ["rev-parse", "--verify", "--quiet", "--symbolic-full-name", f"{branch}@{{upstream}}"],
        GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
    )
    if sym.returncode == 0:
        ref_name = sym.stdout.strip()
        if not ref_name.startswith("refs/remotes/"):
            return None
        return _resolve_commit_ref_strict(
            repo,
            f"{ref_name}^{{commit}}",
            side=side,
            what=f"upstream tracking ref {ref_name!r}",
        )
    if sym.returncode == 1 and not sym.stdout.strip() and not sym.stderr.strip():
        return None
    detail = (
        sym.stderr or sym.stdout or f"git rev-parse {branch}@{{upstream}} rc {sym.returncode}"
    ).strip()
    raise RuntimeError(
        f"the checkpoint cutoff proof cannot read upstream tracking ref for {branch!r} on {side} "
        f"({detail}); the landing is blocked until Git refs can be read"
    )


def _resolve_official_cutoff_ref(repo: Path, source_branch: str, *, side: str) -> str | None:
    """Resolve the verified official ref for ``source_branch`` with zero ``git fetch`` (L97-R2).

    Probes ``branch.<source>.remote`` and ``branch.<source>.merge`` explicitly so broken config,
    local-repo self-tracking (``remote = "."``), or a missing remote-tracking ref never masquerades
    as proven absence and never falls back to the local branch. Only proven-absent tracking config
    (both keys unset, exit 1, empty output) may fall back to local ``refs/heads/<source>``.
    """

    branch = source_branch.strip().removeprefix("refs/heads/").strip()
    if not branch:
        return None
    remote_set, remote_val = _probe_tracking_config_key(repo, f"branch.{branch}.remote", side=side)
    merge_set, merge_val = _probe_tracking_config_key(repo, f"branch.{branch}.merge", side=side)
    if not remote_set and not merge_set:
        return _resolve_commit_ref_strict(
            repo,
            f"{local_branch_ref(branch)}^{{commit}}",
            side=side,
            what=f"local source branch {branch!r}",
        )
    if not (remote_set and merge_set and remote_val and merge_val) or remote_val == ".":
        return None
    return _resolve_remote_tracking_ref(repo, branch, side=side)


def _verify_cutoff_side(
    repo: Path,
    *,
    source_branch: str,
    base_commit: str,
    tip: str,
    side: str,
) -> bool:
    """Verify (a) readability, (b) tip ancestry, and (c) verified official-line ancestry of B."""

    if not base_commit:
        return False
    require_readable_commit(repo, base_commit, what=f"the master's recorded {side} base")
    if not require_ancestor(
        repo,
        base_commit,
        tip,
        what=f"the master's recorded {side} base {base_commit} against {side} tip {tip}",
    ):
        return False
    official = _resolve_official_cutoff_ref(repo, source_branch, side=side)
    if official is None:
        return False
    return require_ancestor(
        repo,
        base_commit,
        official,
        what=f"the master's recorded {side} base {base_commit} against official {side} ref {official}",
    )


def _verified_checkpoint_base_cutoff(
    series: WorktreeContract,
    *,
    code_tip: str,
    memory_tip: str,
) -> _VerifiedCutoff | None:
    """Verify paired cutoff B = (code_base_commit, memory_base_commit) for checkpoint proofs.

    Trusted only because check (c) ties B to the upstream tracking ref (or local source branch
    when tracking config is proven absent) so a local sync alone cannot widen admission. Readable
    off-upstream B or broken/missing tracking config returns ``None`` to fail closed via full proof;
    Git read failures and unreadable commits raise directly.
    """

    code_ok = _verify_cutoff_side(
        series.code_repo_path,
        source_branch=series.code_source_branch,
        base_commit=series.code_base_commit,
        tip=code_tip,
        side="code",
    )
    if series.memory_mode != "external":
        return (
            _VerifiedCutoff(code_base=series.code_base_commit, memory_base="") if code_ok else None
        )
    if series.memory_repo_path is None:
        raise RuntimeError(
            f"master {series.task_id!r} uses external memory but its contract "
            f"{series.contract_path} has no memory repo_path; set memory.repo_path there and retry"
        )
    memory_ok = _verify_cutoff_side(
        series.memory_repo_path,
        source_branch=series.memory_source_branch,
        base_commit=series.memory_base_commit,
        tip=memory_tip,
        side="memory",
    )
    if not (code_ok and memory_ok):
        return None
    return _VerifiedCutoff(code_base=series.code_base_commit, memory_base=series.memory_base_commit)


def _leaf_covered_by_cutoff(
    series: WorktreeContract,
    leaf: WorktreeContract,
    cutoff: _VerifiedCutoff,
) -> bool:
    """Whether a landed leaf lies wholly at or below the paired verified cutoff B (L97-R3)."""

    code_covered = require_ancestor(
        series.code_repo_path,
        leaf.code_base_commit,
        leaf.integrated_code_commit,
        what=f"leaf {leaf.leaf_id!r} code base {leaf.code_base_commit}",
    ) and require_ancestor(
        series.code_repo_path,
        leaf.integrated_code_commit,
        cutoff.code_base,
        what=f"leaf {leaf.leaf_id!r} integrated code {leaf.integrated_code_commit}",
    )
    if not code_covered or series.memory_mode != "external":
        return code_covered
    assert series.memory_repo_path is not None
    return require_ancestor(
        series.memory_repo_path,
        leaf.memory_base_commit,
        leaf.integrated_memory_content_commit,
        what=f"leaf {leaf.leaf_id!r} memory base {leaf.memory_base_commit}",
    ) and require_ancestor(
        series.memory_repo_path,
        leaf.integrated_memory_content_commit,
        cutoff.memory_base,
        what=f"leaf {leaf.leaf_id!r} integrated memory {leaf.integrated_memory_content_commit}",
    )


def _partition_cutoff_prefix(
    series: WorktreeContract,
    ordered: Sequence[_ChainItem],
    cutoff: _VerifiedCutoff,
) -> _CutoffPartition | None:
    """Split totally ordered nonempty generations into a validated cutoff partition under B.

    Delegates prefix monotonicity directly to ``series_chain.policy.partition_cutoff_prefix_indices``
    and returns ``None`` if covered generations do not form a contiguous prefix, signaling the
    caller to retain the full historical chain proof.
    """

    covered_flags = tuple(
        _leaf_covered_by_cutoff(series, _item_contract(item), cutoff) for item in ordered
    )
    indices = partition_cutoff_prefix_indices(covered_flags)
    if indices is None:
        return None
    return _CutoffPartition(
        historical=tuple(ordered[index] for index in indices.historical_indices),
        pending=tuple(ordered[index] for index in indices.pending_indices),
        cutoff=cutoff,
    )
