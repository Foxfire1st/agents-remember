"""The gate at the landing routes: master and checkpoint landing, and record landing (MIK-R09).

**Master routes (rule 4).** A master-to-parent landing and a checkpoint landing

* run the validator (MIK-R22) on the master's memory commit, against the parent line's memory tip
  (the worktree layer runs it through ``memory_commit_refusal``, the one route entry point);
* compute the MIK-R03 state, at the master's code commit, of every entry of the master's memory
  tree at a path the master's **net** code diff changed (the merge base of the parent line's code
  tip and the master's commit, to that commit). A ``stale`` entry refuses the landing; the remedy
  is a knowledge-maintenance leaf within the master. An ``unverifiable`` entry refuses it too,
  naming why (L09 review R1, finding 4): a Git read that failed or timed out, or a tree that cannot
  be read, blocks it as an unreadable input; any other reason (a locator kind that cannot be
  re-resolved) is named as unverifiable at landing. Nothing is let through unobserved.

**Master history files (MIK-R52 rule 5).** Every history file the landed memory commit holds and
no base holds closed must be closed, name an owner the master accounts for, and be byte-identical
to the same path in the owner's recorded publication. Owners are resolved in one function
(:func:`resolve_history_owners`): a leaf with a landed enclosure under the master, a direct
landing recorded in the series' operation journal, or a crossing sync whose merge the chain proof
admits. Each failing file is one finding with its reason.

**Record landing (rule 3).** It commits no memory: it checks that the landed memory commit passes
the validator (again through ``memory_commit_refusal``) against the parent line the task synced
from and, for a leaf, that the leaf's history file is ``closed`` in it. A memory commit made before the repository was converted carries no layout marker and is
exempt; the worktree layer decides that with its marker probe before it asks.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from agents_remember.application.knowledge_currentness.observe import (
    CodeTree,
    EntryObservation,
    OpenedCodeTree,
    open_code_tree,
)
from agents_remember.application.knowledge_gate.document_staleness import (
    DocumentStaleness,
    _changed_paths,
    document_staleness,
)
from agents_remember.application.knowledge_gate.formal import formal_landing_gate_findings
from agents_remember.application.knowledge_gate.gate import RUN_INCOMPLETE, GateFinding
from agents_remember.application.knowledge_gate.predicates import GateContext, GitReadFailed
from agents_remember.application.knowledge_worklist.knowledge import (
    KnowledgeSide,
    KnowledgeSideUnreadable,
)
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    read_git_blobs_bytes,
    run_git,
    run_git_bytes,
)
from agents_remember.memory.knowledge_index import MemoryTreeError, git_tree_snapshot
from agents_remember.models.knowledge_files.converted_reviews import is_converted_reviews_path
from agents_remember.models.knowledge_files.documents import (
    KNOWLEDGE_ROOT,
    history_path,
    owner_history_attempt,
)
from agents_remember.models.knowledge_files.history import is_closed_history, is_open_history
from agents_remember.models.lifecycles.operation import LifecycleOperationRecord
from agents_remember.tasks.document_refs import TaskDocumentRefError
from agents_remember.worktrees.integration.direct_landing.direct_landing_operation import (
    direct_landing_store,
)
from agents_remember.worktrees.integration.landing_debt.format import format_landing_refusal
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_store import (
    LifecycleOperationReadError,
)
from agents_remember.worktrees.queue.closeout_queue import CloseoutQueueError
from agents_remember.worktrees.series_chain import (
    ExpansionTips,
    GenerationKey,
    LandedLeafGeneration,
    expand_landed_leaf_generations,
)
from agents_remember.worktrees.series_leaf_contracts import exact_atomic_leaf_contracts
from agents_remember.worktrees.services import (
    DEPENDENTS_STALE_CODE,
    STALE_AT_LANDING_CODE,
    UNVERIFIABLE_AT_LANDING_CODE,
    LandingGateFinding,
    LandingGateRequest,
    LandingGateVerdict,
    StaleDocumentsDebt,
    StaleEntryDebt,
)
from agents_remember.worktrees.worktree_contract import (
    ContractError,
    WorktreeContract,
    load_contract,
)

__all__ = [
    "STALE_AT_LANDING",
    "UNVERIFIABLE_AT_LANDING",
    "DocumentStaleness",
    "_changed_paths",
    "document_staleness",
    "landing_refusal",
    "landing_verdict",
    "net_stale_entries",
    "resolve_history_owners",
]

STALE_AT_LANDING = STALE_AT_LANDING_CODE
UNVERIFIABLE_AT_LANDING = UNVERIFIABLE_AT_LANDING_CODE
HISTORY_NOT_CLOSED = "knowledge-history-not-closed"
HISTORY_UNOWNED = "knowledge-history-unowned"
HISTORY_NOT_IDENTICAL = "knowledge-history-not-identical"
DEPENDENTS_STALE = DEPENDENTS_STALE_CODE


def _git(repository: Path, *args: str) -> str | None:
    result = run_git_bytes(
        repository, list(args), GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS)
    )
    return (
        result.stdout.decode("utf-8", errors="surrogateescape") if result.returncode == 0 else None
    )


def _to_landing_finding(finding: GateFinding) -> LandingGateFinding:
    return LandingGateFinding(code=finding.code, path=finding.path, message=finding.message)


def _documents_debt(staleness: DocumentStaleness, *, master_end: bool) -> StaleDocumentsDebt:
    return StaleDocumentsDebt(
        count=staleness.count,
        documents=staleness.documents,
        refused_since_base=staleness.made_stale_since_base,
        refused_by_own_leaf=staleness.made_stale_by_leaf_ids,
        already_stale=staleness.already_stale,
        repaired_on_parent=staleness.repaired_on_parent,
        uncomputable=staleness.uncomputable,
        unverifiable=staleness.unverifiable,
        answer=staleness.answer(name_already_stale=master_end),
    )


def landing_verdict(request: LandingGateRequest) -> LandingGateVerdict:
    """Typed landing gate verdict separating findings, typed debt, and inherited open history."""

    try:
        return _evaluate_verdict(request)
    except subprocess.SubprocessError as error:
        finding = LandingGateFinding(
            RUN_INCOMPLETE,
            "git",
            f"a Git call failed or timed out ({type(error).__name__}: {error}); the landing "
            "is blocked until the trees can be read",
        )
        return LandingGateVerdict(findings=(finding,))


def landing_refusal(request: LandingGateRequest) -> str | None:
    """Why this landing is refused, or ``None``: formatted rule-grouped without silent truncation."""

    verdict = landing_verdict(request)
    if not verdict.findings:
        return None
    return format_landing_refusal(
        request.memory_commit,
        verdict.findings,
        stale_documents=verdict.stale_documents,
    )


def _evaluate_verdict(request: LandingGateRequest) -> LandingGateVerdict:
    findings: list[GateFinding] = []
    stale_entries: list[StaleEntryDebt] = []
    inherited_open: tuple[str, ...] = ()
    stale_documents: StaleDocumentsDebt | None = None
    if request.leaf_owner:
        findings += _history_closed(request)
    if request.code_base:
        entry_findings, stale_entries = _net_stale_entries_detailed(request)
        findings += entry_findings
    findings += formal_landing_gate_findings(request)
    if request.series_contract is not None and request.leaf_owner is None:
        try:
            owner_findings, inherited_open = _master_history_ownership_check(request)
            findings += owner_findings
        except (RuntimeError, subprocess.SubprocessError) as error:
            findings.append(
                GateFinding(
                    RUN_INCOMPLETE,
                    "history-ownership",
                    f"the history owner check cannot be read ({type(error).__name__}: {error}); "
                    "the landing is blocked until the trees can be read",
                )
            )
    if request.code_base:
        # The master's end examines every document (rule 8); a checkpoint and an ordinary landing
        # read only what the change can move (rule 3's last clause). A checkpoint reports debt and
        # refuses nothing for it: the master is not finished yet (F10).
        staleness = document_staleness(request, full=request.master_end)
        stale_documents = _documents_debt(staleness, master_end=request.master_end)
        if staleness.uncomputable is not None and request.master_end:
            findings.append(
                GateFinding(
                    RUN_INCOMPLETE,
                    "dependents",
                    f"the documents this master's end made stale cannot be computed "
                    f"({staleness.uncomputable}); a final master refuses an uncomputable result",
                )
            )
        elif staleness.unverifiable and request.master_end:
            findings.append(
                GateFinding(
                    UNVERIFIABLE_AT_LANDING,
                    "dependents",
                    "the documents of this master's end cannot all be observed: "
                    + "; ".join(staleness.unverifiable)
                    + ". Read them with knowledge_read view=dependent, compact=false; the remedy is a "
                    "task of this master that changes the document or confirms it (MIK-R124 rule 8)",
                )
            )
        elif staleness.count and request.master_end:
            findings.append(
                GateFinding(
                    DEPENDENTS_STALE,
                    "dependents",
                    staleness.refusal_message(),
                )
            )
    return LandingGateVerdict(
        findings=tuple(_to_landing_finding(one) for one in findings),
        stale_entries=tuple(stale_entries),
        stale_documents=stale_documents,
        inherited_open_history=inherited_open,
    )


def _history_closed(request: LandingGateRequest) -> list[GateFinding]:
    """Rule 3: in the landed memory commit the leaf's history file exists and is ``closed``."""

    assert request.leaf_owner is not None
    path = _latest_history_path(request)
    if isinstance(path, GateFinding):
        return [path]
    listed = _git(
        request.memory_repository,
        "rev-parse",
        "--verify",
        "--quiet",
        f"{request.memory_commit}:{path}",
    )
    data = None
    if listed is not None and listed.strip():
        data = read_git_blobs_bytes(request.memory_repository, [listed.strip()]).get(listed.strip())
        if data is None:  # listed but unreadable: an unreadable input, never "absent"
            return [_unreadable(path, f"the history blob {listed.strip()} cannot be read")]
    if is_closed_history(data):
        return []
    state = "is absent" if data is None else "is not closed"
    return [
        GateFinding(
            HISTORY_NOT_CLOSED,
            path,
            f"the leaf's history file {state} in the landed memory commit; the closeout's memory "
            "commit closes it (MIK-R07 rule 7), so this commit is not a closed-out leaf's",
        )
    ]


def _latest_history_path(request: LandingGateRequest) -> str | GateFinding:
    """The leaf's latest history file in the landed commit (a reopened leaf's later attempt).

    A listing Git cannot give is an unreadable input, never "only the first attempt": reading the
    plain file then could pass a reopened leaf whose later attempt is still open.
    """

    assert request.leaf_owner is not None
    directory = f"{KNOWLEDGE_ROOT}/history/"
    listed = _git(
        request.memory_repository, "ls-tree", "--name-only", request.memory_commit, "--", directory
    )
    if listed is None:
        return _unreadable(
            directory, f"the landed memory commit's history files cannot be listed ({directory})"
        )
    attempts = {
        attempt: line
        for line in listed.splitlines()
        if (attempt := owner_history_attempt(line.strip(), request.leaf_owner))
    }
    return attempts[max(attempts)] if attempts else history_path(request.leaf_owner)


def _resolve_stale_check_inputs(
    request: LandingGateRequest,
    tree: str,
    *,
    candidate: KnowledgeSide | None,
    code: OpenedCodeTree | None,
) -> tuple[KnowledgeSide, OpenedCodeTree] | GateFinding:
    if candidate is not None:
        side = candidate
    else:
        try:
            side = KnowledgeSide.from_snapshot(
                "K_C", git_tree_snapshot(request.memory_repository, request.memory_commit)
            )
        except (KnowledgeSideUnreadable, MemoryTreeError, OSError, ValueError) as error:
            return _unreadable("K_C", f"{type(error).__name__}: {error}")
    if (
        code is not None
        and code.problem is None
        and code.tree is not None
        and code.tree.tree in (tree, request.code_commit)
        and code.tree.repository.resolve() == request.code_repository.resolve()
    ):
        return side, code
    resolved_code = open_code_tree(CodeTree(request.code_repository, tree))
    if resolved_code.problem is not None:
        return _unreadable("C", resolved_code.problem)
    return side, resolved_code


def _net_stale_entries_detailed(
    request: LandingGateRequest,
    *,
    merge: bool = True,
    candidate: KnowledgeSide | None = None,
    code: OpenedCodeTree | None = None,
) -> tuple[list[GateFinding], list[StaleEntryDebt]]:
    """Every entry at a path the net code diff changed, returning findings and typed stale debt."""

    net = _net_diff(request, merge=merge)
    if isinstance(net, GateFinding):
        return [net], []
    changed, tree = net
    resolved = _resolve_stale_check_inputs(request, tree, candidate=candidate, code=code)
    if isinstance(resolved, GateFinding):
        return [resolved], []
    side, resolved_code = resolved
    context = GateContext(owner=None, history=None, candidate=side, code=resolved_code)
    findings: list[GateFinding] = []
    stale_entries: list[StaleEntryDebt] = []
    try:
        for path in changed:
            for entry_id in side.entries_by_path.get(path, ()):
                observed = context.entry_state(entry_id)
                if observed is None or observed.state == "current":
                    continue
                finding = _not_current(request, path, entry_id, observed)
                findings.append(finding)
                if observed.state == "stale":
                    stale_entries.append(
                        StaleEntryDebt(
                            path=path,
                            entry_id=entry_id,
                            invariant_id=observed.invariant,
                            message=finding.message,
                        )
                    )
        return findings, stale_entries
    except GitReadFailed as error:  # a failed or timed-out read blocks, as an unreadable input
        return [_unreadable("git", f"a Git read failed at the master's code commit: {error}")], []


def net_stale_entries(
    request: LandingGateRequest,
    *,
    merge: bool = True,
    candidate: KnowledgeSide | None = None,
    code: OpenedCodeTree | None = None,
) -> list[GateFinding]:
    """Every entry at a path the net code diff changed must be current at the candidate tree.

    ``merge=True`` is the master's landing: the net diff runs from the merge base of the recorded
    base and the landing's code commit. ``merge=False`` is a leaf's closeout:
    the candidate is a tree, so the diff runs straight from the contract's
    recorded base, and a leaf closeout refuses exactly as the master's landing does.
    """

    findings, _stale = _net_stale_entries_detailed(
        request, merge=merge, candidate=candidate, code=code
    )
    return findings


def _net_diff(
    request: LandingGateRequest, *, merge: bool = True
) -> tuple[list[str], str] | GateFinding:
    """The paths the net diff changed, and its code tree; or why they cannot be read."""

    assert request.code_base is not None
    merge_base = (
        _git(request.code_repository, "merge-base", request.code_base, request.code_commit)
        if merge
        else request.code_base
    )
    tree = _git(
        request.code_repository,
        "rev-parse",
        "--verify",
        "--quiet",
        f"{request.code_commit}^{{tree}}",
    )
    if merge_base is None or tree is None:
        return _unreadable(
            "C", f"the master's net code diff from {request.code_base} cannot be read"
        )
    changed = _git(
        request.code_repository,
        "diff",
        "--name-only",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        merge_base.strip(),
        request.code_commit,
        "--",
    )
    if changed is None:
        return _unreadable("C", "the master's net code diff cannot be listed")
    return sorted({one for one in changed.split("\0") if one}), tree.strip()


def _not_current(
    request: LandingGateRequest, path: str, entry_id: str, observed: EntryObservation
) -> GateFinding:
    code = STALE_AT_LANDING if observed.state == "stale" else UNVERIFIABLE_AT_LANDING
    return GateFinding(
        code,
        path,
        f"{entry_id} of {observed.invariant} is {observed.state} at the candidate code tree "
        f"{request.code_commit} ({observed.reason}); the net code diff changed its path and "
        "no row and re-anchor made it current",
    )


def _unreadable(name: str, detail: str) -> GateFinding:
    return GateFinding(RUN_INCOMPLETE, name, f"{detail}; an unreadable tree blocks the landing")


def _commit_blob_ids(repository: Path, commit: str, directory: str) -> dict[str, str] | None:
    """Map every blob path under ``directory`` at ``commit`` to its blob id; ``None`` if unreadable."""

    listed = _git(repository, "ls-tree", "-r", commit, "--", directory)
    if listed is None:
        return None
    ids: dict[str, str] = {}
    for line in listed.splitlines():
        head, tab, path = line.partition("\t")
        parts = head.split()
        if tab and len(parts) == 3 and parts[1] == "blob":
            ids[path] = parts[2]
    return ids


def _listed_history_blobs(
    request: LandingGateRequest,
) -> tuple[dict[str, str], list[dict[str, str]], dict[str, bytes]] | GateFinding:
    """List the landed and base history blobs and read them in one batch.

    Returns ``(landed_ids, bases, blobs)`` or the finding when a side cannot be listed.
    """

    landed_ids = _commit_blob_ids(
        request.memory_repository, request.memory_commit, f"{KNOWLEDGE_ROOT}/history/"
    )
    if landed_ids is None:
        return _unreadable(
            f"{KNOWLEDGE_ROOT}/history/",
            "the landed memory commit's history files cannot be listed",
        )
    bases = [
        _commit_blob_ids(request.memory_repository, base, f"{KNOWLEDGE_ROOT}/history/")
        for base in request.memory_bases
    ]
    if any(ids is None for ids in bases):
        return _unreadable(
            f"{KNOWLEDGE_ROOT}/history/",
            "a comparison base's history files cannot be listed",
        )
    wanted = {path for path in landed_ids if path.endswith(".json")}
    blob_ids = [landed_ids[path] for path in wanted]
    for base in bases:
        assert base is not None
        blob_ids += [blob for path, blob in base.items() if path in wanted]
    try:
        blobs = read_git_blobs_bytes(request.memory_repository, blob_ids)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        return _unreadable(
            f"{KNOWLEDGE_ROOT}/history/",
            f"history blobs cannot be read ({type(error).__name__}: {error})",
        )
    return landed_ids, [base for base in bases if base is not None], blobs


def _history_owner_id(path: str) -> str | None:
    """The history owner a ``knowledge/history/`` file names, or ``None`` outside the shape."""

    match = _HISTORY_OWNER_PATTERN.match(path)
    return match[1] if match else None


def _collect_leaf_history_sources(
    enclosures: Mapping[str, WorktreeContract],
    generations: Mapping[GenerationKey, LandedLeafGeneration],
) -> tuple[dict[str, list[str]], list[WorktreeContract]]:
    """Collect per-leaf memory publications and crossing-head contracts across verified generations."""

    leaf_commits: dict[str, list[str]] = {}
    head_contracts: list[WorktreeContract] = []

    def record(leaf_id: str, publication: str) -> None:
        if not leaf_id or not publication:
            return
        commits = leaf_commits.setdefault(leaf_id, [])
        if publication not in commits:
            commits.append(publication)

    for gen in generations.values():
        contract = gen.contract
        head_contracts.append(contract)
        record(
            gen.leaf_id,
            contract.memory_content_commit or contract.integrated_memory_content_commit,
        )
    for leaf in enclosures.values():
        if (
            leaf.integration_status != "completed"
            or GenerationKey(leaf.leaf_id, "live") in generations
        ):
            continue
        if leaf.integrated_code_commit or leaf.integrated_memory_content_commit:
            continue
        if leaf.leaf_id and leaf.memory_content_commit:
            head_contracts.append(leaf)
            record(leaf.leaf_id, leaf.memory_content_commit)
    return leaf_commits, head_contracts


def resolve_history_owners(
    request: LandingGateRequest, series: WorktreeContract, paths: list[str]
) -> dict[str, list[_HistoryOwner]] | GateFinding:
    """Resolve, in one function, every owner a master-level landing may hold history files from.

    Owners are verified on-tip landed leaf generations (live plus archived predecessors), direct
    landings recorded in the series' operation journal, or crossing syncs whose merge the chain
    proof admits. An unreadable enclosure contract, tampered archive chain, or unreadable
    operation journal refuses as ``RUN_INCOMPLETE``, naming the file.
    """

    try:
        enclosures = exact_atomic_leaf_contracts(series, require_all=False)
        generations = expand_landed_leaf_generations(
            series,
            enclosures,
            tips=ExpansionTips(code_tip=request.code_commit, memory_tip=request.memory_commit),
            require_all=False,
        )
    except (
        CloseoutQueueError,
        ContractError,
        TaskDocumentRefError,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
        ValueError,
    ) as error:
        return GateFinding(
            RUN_INCOMPLETE,
            series.contract_path.as_posix(),
            f"the master's leaf enclosures cannot be read ({type(error).__name__}: {error}); "
            "the landing is blocked until every enclosure is accounted for",
        )
    leaf_commits, head_contracts = _collect_leaf_history_sources(enclosures, generations)
    direct = _direct_landing_commits(series)
    if isinstance(direct, GateFinding):
        return direct
    heads = _recorded_crossing_heads(series, head_contracts)
    return _claim_history_paths(request, paths, leaf_commits, direct, heads)


def _claim_history_paths(
    request: LandingGateRequest,
    paths: list[str],
    leaf_commits: dict[str, list[str]],
    direct: list[str],
    heads: list[str],
) -> dict[str, list[_HistoryOwner]]:
    """Claim every newly closed history path for its leaf, direct landing or crossing head owners."""

    owners: dict[str, list[_HistoryOwner]] = {}
    for path in paths:
        candidates = owners.setdefault(path, [])
        owner_id = _history_owner_id(path)
        if owner_id is not None:
            for commit in leaf_commits.get(owner_id, ()):
                candidates.append(_HistoryOwner("leaf", f"leaf {owner_id!r}", commit))
        for commit in direct:
            if _commit_holds_path(request, commit, path):
                candidates.append(
                    _HistoryOwner("direct", f"the direct landing at {commit}", commit)
                )
        for commit in heads:
            if _commit_holds_path(request, commit, path):
                candidates.append(
                    _HistoryOwner("crossing", f"the crossing sync at {commit}", commit)
                )
    return owners


def _commit_holds_path(request: LandingGateRequest, commit: str, path: str) -> bool:
    """Whether ``commit`` sits on the landed line and holds ``path``.

    A publication off the landed line owns nothing here: the same bytes from another line would
    admit a file that never landed on this one. A legitimate non-ancestor therefore answers
    False and keeps that policy. A commit Git cannot read refuses instead: a failed read never
    passes as absence (MIK-R52 F01).
    """

    repository = request.memory_repository
    ancestry = run_git(
        repository,
        ["merge-base", "--is-ancestor", commit, request.memory_commit],
        GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
    )
    if ancestry.returncode == 1:
        return False
    if ancestry.returncode != 0:
        detail = (ancestry.stderr or "").strip()
        raise RuntimeError(
            f"the history owner check cannot read the ancestry of {commit} to the landed "
            f"memory commit {request.memory_commit} (git merge-base rc {ancestry.returncode}"
            + (f": {detail}" if detail else "")
            + "); the landing is not judged"
        )
    read = run_git(
        repository,
        ["rev-parse", "--verify", "--quiet", f"{commit}:{path}"],
        GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
    )
    if read.returncode == 1:
        # ``rev-parse --verify --quiet`` answers 1 only for a path the readable commit does
        # not hold: genuinely absent, which owns nothing here.
        return False
    if read.returncode != 0:
        detail = (read.stderr or "").strip()
        raise RuntimeError(
            f"the history owner check cannot read {path} at {commit} "
            f"(git rev-parse rc {read.returncode}"
            + (f": {detail}" if detail else "")
            + "); the landing is not judged"
        )
    return True


def _direct_landing_commits(series: WorktreeContract) -> list[str] | GateFinding:
    """The recorded memory commits of the series' direct landings, oldest first.

    The series' operation journal is the current direct-landing record plus every archived
    generation beside it. A journal that cannot be read refuses as the returned finding, naming
    the file.
    """

    try:
        store = direct_landing_store(series)
        records: list[dict[str, object]] = []
        current = store.read()
        if current is not None:
            records.append(current.model_dump(mode="json"))
        archives = sorted(
            store.path.parent.glob(f"{store.path.stem}.generation-*.json"),
            key=_generation_number,
        )
    except (LifecycleOperationReadError, OSError, RuntimeError, ValueError) as error:
        return GateFinding(
            RUN_INCOMPLETE,
            series.contract_path.as_posix(),
            f"the series' direct-landing journal cannot be read ({type(error).__name__}: "
            f"{error}); the landing is blocked until its direct landings are accounted for",
        )
    commits: list[str] = []
    for archive in archives:
        try:
            payload = json.loads(archive.read_text(encoding="utf-8"))
            record = LifecycleOperationRecord.model_validate(payload)
        except (OSError, ValueError) as error:
            return GateFinding(
                RUN_INCOMPLETE,
                archive.as_posix(),
                f"the series' direct-landing journal entry cannot be read "
                f"({type(error).__name__}: {error}); the landing is blocked until its direct "
                "landings are accounted for",
            )
        records.append(record.model_dump(mode="json"))
    for record in records:
        result = record.get("result")
        commit = result.get("memoryContentCommit") if isinstance(result, dict) else None
        if isinstance(commit, str) and commit and commit not in commits:
            commits.append(commit)
    return commits


def _recorded_crossing_heads(
    series: WorktreeContract, enclosures: Sequence[WorktreeContract]
) -> list[str]:
    """The recorded memory heads of the chain's own syncs across verified on-tip generations."""

    heads: list[str] = []
    contracts = [series, *enclosures]
    for contract in contracts:
        for entry in contract.sync_log:
            head = entry.get("memoryHeadTo", "")
            if head and head not in heads:
                heads.append(head)
    return heads


def _owned_history_finding(
    request: LandingGateRequest,
    owners: dict[str, list[_HistoryOwner]],
    path: str,
    data: bytes | None,
) -> list[GateFinding]:
    """The one finding for a newly closed history file: closed, owned and identical, or why not."""

    if not is_closed_history(data):
        state = "is absent" if data is None else "is not closed"
        return [
            GateFinding(
                HISTORY_NOT_CLOSED,
                path,
                f"the history file {state} in the landed memory commit; every history file a "
                "master-level landing newly closes is closed by its owner's publication",
            )
        ]
    candidates = owners.get(path, [])
    if not candidates:
        return [
            GateFinding(
                HISTORY_UNOWNED,
                path,
                "the history file names no owner the master accounts for: a leaf with a landed "
                "enclosure under this master, a direct landing recorded in the series' operation "
                "journal, or a crossing sync whose merge the chain proof admits; a hand-made "
                "memory commit, a fabricated or edited closed history file and a commit outside "
                "a leaf do not pass a landing",
            )
        ]
    unreadable: list[str] = []
    tried: list[str] = []
    for owner in candidates:
        blob = _git(
            request.memory_repository,
            "rev-parse",
            "--verify",
            "--quiet",
            f"{owner.commit}:{path}",
        )
        if blob is None or not blob.strip():
            # The owner's publication holds no such path: tried, not unreadable.
            tried.append(f"{owner.name} at {owner.commit} (no such path)")
            continue
        try:
            published = read_git_blobs_bytes(request.memory_repository, [blob.strip()]).get(
                blob.strip()
            )
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            published = None
        if published is None:
            unreadable.append(f"{owner.name} at {owner.commit}")
        elif published == data:
            return []
        else:
            tried.append(f"{owner.name} at {owner.commit}")
    if unreadable and not tried:
        return [
            GateFinding(
                RUN_INCOMPLETE,
                path,
                f"the owner's recorded publication cannot be read ({'; '.join(unreadable)}); "
                "an unreadable input blocks the landing",
            )
        ]
    return [
        GateFinding(
            HISTORY_NOT_IDENTICAL,
            path,
            "the history file differs from the same path in every recorded publication that "
            f"owns it ({'; '.join(tried + unreadable)}); a fabricated or edited closed history "
            "file does not pass a landing",
        )
    ]


_HISTORY_OWNER_PATTERN = re.compile(r"^knowledge/history/(.+?)(?:-attempt-\d+)?\.json$")
_GENERATION_PATTERN = re.compile(r"\.generation-(\d+)\.json$")


def _generation_number(path: Path) -> tuple[int, str]:
    """Sort a generation archive oldest first (numeric generation, then name)."""

    match = _GENERATION_PATTERN.search(path.name)
    return (int(match[1]), path.name) if match else (0, path.name)


@dataclass(frozen=True)
class _HistoryOwner:
    """One recorded publication a master-level landing may hold a history file from (rule 5)."""

    kind: str  # "leaf" | "direct" | "crossing"
    name: str  # how the refusal names the owner
    commit: str  # the recorded publication commit the bytes are compared with


def _master_history_ownership_check(
    request: LandingGateRequest,
) -> tuple[list[GateFinding], tuple[str, ...]]:
    """MIK-R52 rule 5 & L93-R2: check newly closed history and track untouched open base history.

    A history file still ``closed: false`` in the landed commit and byte-identical to ``bases[0]``
    is excluded from ``newly_closed`` and returned as non-refusing ``inherited_open_history``.
    New, modified, or newly closed history files remain strictly judged for ownership and exact
    byte-identity.
    """

    assert request.series_contract is not None
    listed = _listed_history_blobs(request)
    if isinstance(listed, GateFinding):
        return [listed], ()
    landed_ids, bases, blobs = listed
    target_base = bases[0] if bases else {}
    newly_closed: list[str] = []
    inherited_open: list[str] = []
    for path in sorted(landed_ids):
        if not path.endswith(".json") or is_converted_reviews_path(path):
            continue
        if any(path in base and is_closed_history(blobs.get(base[path])) for base in bases):
            continue
        landed_bytes = blobs.get(landed_ids[path])
        if (
            landed_bytes is not None
            and is_open_history(landed_bytes)
            and path in target_base
            and blobs.get(target_base[path]) == landed_bytes
        ):
            inherited_open.append(path)
            continue
        newly_closed.append(path)
    if not newly_closed:
        return [], tuple(inherited_open)
    try:
        series = load_contract(Path(request.series_contract))
    except (ContractError, OSError, ValueError) as error:
        return [
            GateFinding(
                RUN_INCOMPLETE,
                request.series_contract,
                f"the series contract cannot be read ({type(error).__name__}: {error}); the "
                "landing is blocked until its enclosures can be accounted for",
            )
        ], tuple(inherited_open)
    owners = resolve_history_owners(request, series, newly_closed)
    if isinstance(owners, GateFinding):
        return [owners], tuple(inherited_open)
    findings: list[GateFinding] = []
    for path in newly_closed:
        findings += _owned_history_finding(request, owners, path, blobs.get(landed_ids[path]))
    return findings, tuple(inherited_open)


def _master_history_ownership(request: LandingGateRequest) -> list[GateFinding]:
    """MIK-R52 rule 5: every newly closed history file is closed, owned and identical."""

    findings, _inherited = _master_history_ownership_check(request)
    return findings
