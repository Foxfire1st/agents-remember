"""Formal-verification gate policy checks: exceptions, proof targets, and Reviewer replay."""

from __future__ import annotations

import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from agents_remember.application.verification_impact import TreeFormalGraphView
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git_bytes,
)
from agents_remember.models.knowledge_files.decisions import derived_status, superseded_by
from agents_remember.models.knowledge_files.documents import KNOWLEDGE_ROOT, RECORD_DIRECTORIES
from agents_remember.models.knowledge_files.formal import (
    FORMAL_SOURCES_PREFIX,
    FormalReplayAttestation,
    FormalReplayRun,
)
from agents_remember.models.knowledge_files.history import HistoryFile
from agents_remember.models.knowledge_files.records import DecisionRecord
from agents_remember.models.verification.graph import (
    FormalClaimImpact,
    FormalClaimNode,
    FormalImpactReport,
    FormalPackageNode,
)
from agents_remember.tasks.document import ReviewState, TaskDocument
from agents_remember.tasks.route_review import ReviewRound, passed_memory_round

if TYPE_CHECKING:
    from agents_remember.application.knowledge_gate.gate import GateFinding

FORMAL_CLAIM_STALE: Final = "formal-claim-stale"
FORMAL_CLAIM_FAILED: Final = "formal-claim-failed"
FORMAL_IMPACT_INCOMPLETE: Final = "formal-impact-incomplete"
FORMAL_REPLAY_MISSING: Final = "formal-replay-missing"
FORMAL_REPLAY_MISMATCH: Final = "formal-replay-mismatch"
FORMAL_PROOF_TARGET_MISSING: Final = "formal-proof-target-missing"
FORMAL_EXCEPTION_UNAUTHORIZED: Final = "formal-exception-unauthorized"
FORMAL_EXCEPTION_STALE: Final = "formal-exception-stale"
PENDING_REVIEWER_REPLAY: Final = "pending_reviewer_replay"

_APPROVAL_TOKENS: Final = ("exception", "exempt", "waiv", "approv", "authoriz")
_MISSING_CLAIM_EXEMPT_TOKENS: Final = (
    "exception",
    "exempt",
    "waiv",
    "without formal",
    "no formal",
    "approv",
    "authoriz",
)
_KNOWLEDGE_SENSITIVE_PREFIXES: Final = (
    f"{KNOWLEDGE_ROOT}/{RECORD_DIRECTORIES['proof_package']}/",
    f"{KNOWLEDGE_ROOT}/{RECORD_DIRECTORIES['formal_claim']}/",
    FORMAL_SOURCES_PREFIX,
    f"{KNOWLEDGE_ROOT}/invariants/",
    f"{KNOWLEDGE_ROOT}/families/",
    f"{KNOWLEDGE_ROOT}/assumptions/",
)


@dataclass(frozen=True)
class ReplayCheckInput:
    """Inputs for phase-aware Reviewer ``formalReplay`` verification."""

    required_packages: Sequence[str]
    cand_view: TreeFormalGraphView
    manifest_resolution_id: str | None
    attestations: Sequence[FormalReplayAttestation]
    attestation_problem: str | None
    require_reviewer_replay: bool


def make_formal_finding(code: str, path: str, message: str) -> GateFinding:
    from agents_remember.application.knowledge_gate.gate import GateFinding  # noqa: PLC0415

    return GateFinding(code=code, path=path, message=message)


def git_text(repository: Path, *args: str) -> str | None:
    try:
        result = run_git_bytes(
            repository, list(args), GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS)
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", errors="surrogateescape")


def _tree_signature(repository: Path, treeish: str) -> dict[str, str] | None:
    listed = git_text(repository, "ls-tree", "-r", treeish, "--", KNOWLEDGE_ROOT)
    if listed is None:
        return None
    sig: dict[str, str] = {}
    for line in listed.splitlines():
        head, tab, path = line.partition("\t")
        parts = head.split()
        if (
            tab
            and len(parts) == 3
            and parts[1] == "blob"
            and path.startswith(_KNOWLEDGE_SENSITIVE_PREFIXES)
        ):
            sig[path] = parts[2]
    return sig


def _decision_text_approves(
    text: str, *, identifiers: Sequence[str], tokens: Sequence[str]
) -> bool:
    low = text.lower()
    if "developer" not in low:
        return False
    if not any(ident in text for ident in identifiers if ident):
        return False
    return any(token in low for token in tokens)


def _review_state_developer_approval_texts(state: ReviewState | None) -> tuple[str, ...]:
    if state is None:
        return ()
    texts: list[str] = []
    if state.developerApproval:
        texts.append(state.developerApproval)
    if state.approval is not None and "developer" in state.approval.by.lower():
        texts.append(state.approval.text)
    return tuple(texts)


def _task_doc_approves_exception(doc: TaskDocument | None, claim: FormalClaimNode) -> bool:
    if doc is None or claim.exception is None or claim.exception.authorizer != "developer":
        return False
    identifiers = (claim.id, claim.target_id)
    for review_state in (doc.memoryReviewState, doc.reviewState):
        for text in _review_state_developer_approval_texts(review_state):
            if any(ident in text for ident in identifiers):
                return True
    for entry in doc.decisions:
        combined = f"{entry.decision}\n{entry.rationale}"
        if _decision_text_approves(combined, identifiers=identifiers, tokens=_APPROVAL_TOKENS):
            return True
    return False


def _decision_record_exempts_target(
    decisions: Mapping[str, DecisionRecord],
    target_id: str,
    scope_tokens: Sequence[str],
) -> bool:
    if not decisions:
        return False
    superseding = superseded_by(decisions.values())
    for record in decisions.values():
        if (
            derived_status(record, superseding) != "active"
            or "developer" not in record.decider.lower()
        ):
            continue
        combined = "\n".join(
            [
                record.context,
                *record.consequences,
                *(alt.option for alt in record.alternatives if alt.status == "chosen"),
                *(alt.reason for alt in record.alternatives if alt.status == "chosen"),
            ]
        )
        linked_targets = {link.target for link in record.links if isinstance(link.target, str)}
        if target_id not in linked_targets and target_id not in combined:
            continue
        if not any(token in combined.lower() for token in _MISSING_CLAIM_EXEMPT_TOKENS):
            continue
        if not scope_tokens or any(
            tok in combined or tok in linked_targets for tok in scope_tokens
        ):
            return True
    return False


def _task_docs_exempt_target(
    docs: Sequence[TaskDocument],
    target_id: str,
    scope_tokens: Sequence[str],
) -> bool:
    for doc in docs:
        for review_state in (doc.memoryReviewState, doc.reviewState):
            for text in _review_state_developer_approval_texts(review_state):
                if target_id in text and (
                    not scope_tokens or any(tok in text for tok in scope_tokens)
                ):
                    return True
        for entry in doc.decisions:
            combined = f"{entry.decision}\n{entry.rationale}"
            if _decision_text_approves(
                combined, identifiers=(target_id,), tokens=_MISSING_CLAIM_EXEMPT_TOKENS
            ) and (not scope_tokens or any(tok in combined for tok in scope_tokens)):
                return True
    return False


def _replay_run_mismatches(
    run: FormalReplayRun, pkg: FormalPackageNode, manifest_resolution_id: str
) -> list[str]:
    mismatches: list[str] = []
    if run.packageRevision != pkg.revision:
        mismatches.append(f"packageRevision {run.packageRevision} != {pkg.revision}")
    latest = pkg.latest_run
    if latest is None:
        mismatches.append("package has no latestRun to match")
    else:
        if run.sourceClosureSha256 != latest.sourceClosureSha256:
            mismatches.append(
                f"sourceClosureSha256 {run.sourceClosureSha256} != {latest.sourceClosureSha256}"
            )
        if run.emittedBendttSha256 != latest.emittedBendttSha256:
            mismatches.append(
                f"emittedBendttSha256 {run.emittedBendttSha256} != {latest.emittedBendttSha256}"
            )
    if run.resolutionId != manifest_resolution_id:
        mismatches.append(f"resolutionId {run.resolutionId!r} != {manifest_resolution_id!r}")
    if run.outcome != "passed":
        mismatches.append(f"outcome {run.outcome!r} != 'passed'")
    if not run.negativeControlPassed:
        mismatches.append("negativeControlPassed is False")
    if not run.correspondenceReviewed:
        mismatches.append("correspondenceReviewed is False")
    return mismatches


def _round_matches_memory_tree(
    round_: ReviewRound,
    memory_repository: Path,
    candidate_memory_tree: str,
    closed_history_trees: set[str],
) -> bool:
    if round_.memoryTree is None:
        return False
    if round_.memoryTree == candidate_memory_tree:
        return True
    reviewed_sig = _tree_signature(memory_repository, round_.memoryTree)
    cand_sig = _tree_signature(memory_repository, candidate_memory_tree)
    if reviewed_sig is None or cand_sig is None or reviewed_sig != cand_sig:
        return False
    return not closed_history_trees or round_.memoryTree in closed_history_trees


def leaf_replay_problem(
    doc: TaskDocument | None,
    memory_repository: Path,
    candidate_memory_tree: str,
    closed_history_trees: set[str],
) -> tuple[FormalReplayAttestation | None, str | None]:
    state = None if doc is None else doc.memoryReviewState
    if state is None or not state.recordedRounds:
        return (
            None,
            "no passed memory review round with formalReplay is recorded on the task document",
        )
    if state.remainingFindingIds:
        return (
            None,
            f"memory review still has open findings: {', '.join(state.remainingFindingIds)}",
        )
    last = state.recordedRounds[-1]
    if not passed_memory_round(last):
        return None, f"latest memory review round {last.round} did not pass"
    if not _round_matches_memory_tree(
        last, memory_repository, candidate_memory_tree, closed_history_trees
    ):
        return (
            None,
            f"passed memory review round {last.round} targets memory tree {last.memoryTree!r}, "
            f"which does not match candidate formal/knowledge tree {candidate_memory_tree!r}",
        )
    if last.formalReplay is None or not last.formalReplay.confirmed:
        return None, f"passed memory review round {last.round} lacks a confirmed formalReplay"
    return last.formalReplay, None


def collect_landing_attestations(
    histories: Iterable[tuple[str, HistoryFile]],
    task_docs: Sequence[TaskDocument],
) -> list[FormalReplayAttestation]:
    attestations: list[FormalReplayAttestation] = []
    for _path, history in histories:
        if (
            history.closed
            and history.review is not None
            and history.review.formal_replay is not None
            and history.review.formal_replay.confirmed
        ):
            attestations.append(history.review.formal_replay)
    for doc in task_docs:
        state = doc.memoryReviewState
        if state is None or state.remainingFindingIds or not state.recordedRounds:
            continue
        last = state.recordedRounds[-1]
        if (
            passed_memory_round(last)
            and last.formalReplay is not None
            and last.formalReplay.confirmed
        ):
            attestations.append(last.formalReplay)
    return attestations


def _match_package_replay(
    pkg: FormalPackageNode,
    candidates: Sequence[FormalReplayRun],
    manifest_resolution_id: str,
) -> tuple[bool, str]:
    best_mismatches: list[str] | None = None
    for run in candidates:
        mismatches = _replay_run_mismatches(run, pkg, manifest_resolution_id)
        if not mismatches:
            return True, ""
        if best_mismatches is None or len(mismatches) < len(best_mismatches):
            best_mismatches = mismatches
    return False, "; ".join(best_mismatches or ["replay run did not match candidate"])


def evaluate_replay_attestations(
    check: ReplayCheckInput,
) -> tuple[list[GateFinding], list[GateFinding], list[str]]:
    """Verify Reviewer replay attestations for ``check.required_packages`` (phase-aware)."""

    refusing: list[GateFinding] = []
    reports: list[GateFinding] = []
    pending_packages: list[str] = []
    if not check.required_packages or check.manifest_resolution_id is None:
        return refusing, reports, pending_packages

    runs_by_pkg: dict[str, list[FormalReplayRun]] = {}
    for att in check.attestations:
        if att.confirmed:
            for run in att.runs:
                runs_by_pkg.setdefault(run.packageId, []).append(run)

    for pkg_id in check.required_packages:
        pkg = check.cand_view.package(pkg_id)
        if (
            pkg is None
            or pkg.latest_run is None
            or pkg.latest_run.outcome != "passed"
            or not pkg.latest_run.negativeControlPassed
        ):
            continue
        candidates = runs_by_pkg.get(pkg_id, [])
        if not candidates:
            detail = (
                f"proof package {pkg_id} (rev {pkg.revision}) requires independent Reviewer "
                "formalReplay attestation"
                + (f" ({check.attestation_problem})" if check.attestation_problem else "")
            )
            issue = (FORMAL_REPLAY_MISSING, detail)
        else:
            matched, mismatch_text = _match_package_replay(
                pkg, candidates, check.manifest_resolution_id
            )
            if matched:
                continue
            detail = (
                f"Reviewer formalReplay for proof package {pkg_id} does not match candidate "
                f"({mismatch_text})"
            )
            issue = (FORMAL_REPLAY_MISMATCH, detail)
        if check.require_reviewer_replay:
            refusing.append(make_formal_finding(issue[0], pkg.path, issue[1]))
        else:
            pending_packages.append(pkg.id)
            reports.append(make_formal_finding(PENDING_REVIEWER_REPLAY, pkg.path, issue[1]))

    return refusing, reports, pending_packages


def claim_findings(
    *,
    report: FormalImpactReport,
    cand_view: TreeFormalGraphView,
    require_task_approval: bool,
    leaf_doc: TaskDocument | None,
) -> tuple[list[GateFinding], set[str]]:
    findings: list[GateFinding] = []
    authorized_exceptions: set[str] = set()

    for diag in report.incomplete:
        findings.append(
            make_formal_finding(
                FORMAL_IMPACT_INCOMPLETE,
                diag.input,
                f"formal impact analysis is incomplete ({diag.input}): {diag.detail}",
            )
        )

    for item in report.claims:
        if item.removedFromCandidate or item.status == "incomplete":
            continue
        claim_node = cand_view.claim(item.claimId)
        path = item.claimId if claim_node is None else claim_node.path
        if item.hasException:
            assert claim_node is not None
            if require_task_approval and not _task_doc_approves_exception(leaf_doc, claim_node):
                findings.append(
                    make_formal_finding(
                        FORMAL_EXCEPTION_UNAUTHORIZED,
                        path,
                        f"formal claim {item.claimId} carries a FormalException without explicit "
                        "Developer approval recorded on the leaf task document (self-authorization "
                        "is prohibited)",
                    )
                )
            elif not item.exceptionValid:
                findings.append(
                    make_formal_finding(
                        FORMAL_EXCEPTION_STALE,
                        path,
                        f"formal claim {item.claimId} FormalException is stale and reverted to "
                        f"'stale' ({item.exceptionReason or 'binding drift'})",
                    )
                )
            else:
                authorized_exceptions.add(item.claimId)
            continue

        if item.status == "failed":
            findings.append(
                make_formal_finding(
                    FORMAL_CLAIM_FAILED,
                    path,
                    f"formal claim {item.claimId} (package {item.packageId}) failed verification "
                    "or failed its negative control",
                )
            )
        elif item.status == "stale":
            reasons = "; ".join(f"{hit.trigger}: {hit.detail}" for hit in item.triggers)
            findings.append(
                make_formal_finding(
                    FORMAL_CLAIM_STALE,
                    path,
                    f"formal claim {item.claimId} covering {item.targetId} is stale "
                    f"({reasons or 'needs re-verification'})",
                )
            )

    return findings, authorized_exceptions


def proof_required_findings(
    *,
    targets: Sequence[str],
    report: FormalImpactReport,
    decisions: Mapping[str, DecisionRecord],
    task_docs: Sequence[TaskDocument],
    scope_tokens: Sequence[str],
) -> list[GateFinding]:
    findings: list[GateFinding] = []
    live_by_target: dict[str, list[FormalClaimImpact]] = {}
    for item in report.claims:
        if not item.removedFromCandidate:
            live_by_target.setdefault(item.targetId, []).append(item)

    for target_id in targets:
        if live_by_target.get(target_id):
            continue
        if _decision_record_exempts_target(decisions, target_id, scope_tokens):
            continue
        if _task_docs_exempt_target(task_docs, target_id, scope_tokens):
            continue
        findings.append(
            make_formal_finding(
                FORMAL_PROOF_TARGET_MISSING,
                target_id,
                f"proofRequiredTargets declares {target_id}, but no live formal claim covers it "
                "and no explicit Developer decision exempts this target and scope",
            )
        )
    return findings


def formal_summary(
    report: FormalImpactReport,
    refusing: Sequence[GateFinding],
    pending_packages: Sequence[str],
    authorized_exceptions: set[str],
) -> dict[str, Any]:
    if report.state == "incomplete" or any(f.code == FORMAL_IMPACT_INCOMPLETE for f in refusing):
        status = "incomplete"
    elif refusing:
        status = "blocked"
    elif pending_packages:
        status = "pending_reviewer_replay"
    elif authorized_exceptions and all(
        c.claimId in authorized_exceptions for c in report.claims if not c.removedFromCandidate
    ):
        status = "exception"
    else:
        status = "verified"
    summary: dict[str, Any] = {
        "status": status,
        "claimCount": sum(1 for c in report.claims if not c.removedFromCandidate),
        "affectedClaimCount": len(report.affectedClaimIds),
        "findingCount": len(refusing),
    }
    if pending_packages:
        summary["pendingReplayPackages"] = list(pending_packages)
    if authorized_exceptions:
        summary["exceptionClaimIds"] = sorted(authorized_exceptions)
    return summary
