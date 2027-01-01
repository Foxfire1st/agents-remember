"""Render the curator's one enclosure-local memory-quality worklist.

The checklist is an operational artifact, not onboarding and not a task report.  A full
contract-scoped ``memory_quality_check`` replaces the same file on every run so a curator has
one current list rather than a trail of timestamped snapshots.  Worktree cleanup owns its
lifetime through the enclosure's reserved ``reports`` directory.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.kernel.atomic_write import atomic_write_text
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.git_command import run_git
from agents_remember.memory_quality.knowledge_review import (
    AssessmentSummary,
    KnowledgeReview,
    knowledge_review_section,
)
from agents_remember.memory_quality.knowledge_worklist_section import knowledge_worklist_lines
from agents_remember.memory_quality.quality_identity import measured_report_sha256
from agents_remember.models.lifecycles.curator_coherence import (
    CuratorSourceCandidate,
    memory_quality_attestation_dependencies,
)
from agents_remember.models.lifecycles.memory_candidate import MemoryCandidatePairIdentity

REPORT_DIRECTORY_NAME = "reports"
REPORT_FILE_NAME = "curator-memory-quality.md"
ATTESTATION_FILE_NAME = "curator-memory-quality.json"
PROVENANCE_MISSING = "citation_provenance_missing"
QUALITY_PAIR_LOCK_RESOURCE = "curator-memory-quality"


@dataclass(frozen=True, slots=True)
class ChecklistWriteReceipt:
    """Exact before/after snapshot captured at the quality-pair write boundary under lock."""

    path: Path
    prior_bytes: bytes | None
    prior_mode: int
    written_bytes: bytes
    written_mode: int


@dataclass(frozen=True, slots=True)
class _ChecklistWriteRecorder:
    receipts: list[ChecklistWriteReceipt]
    shield: Callable[[], AbstractContextManager[None]] = contextlib.nullcontext


_CHECKLIST_WRITE_RECORDER: ContextVar[_ChecklistWriteRecorder | None] = ContextVar(
    "_ar_checklist_write_recorder", default=None
)


@contextmanager
def record_checklist_writes(
    *, shield: Callable[[], AbstractContextManager[None]] = contextlib.nullcontext
) -> Iterator[list[ChecklistWriteReceipt]]:
    """Capture proven quality-pair writes made by this invocation under shared lock."""
    receipts: list[ChecklistWriteReceipt] = []
    token = _CHECKLIST_WRITE_RECORDER.set(_ChecklistWriteRecorder(receipts, shield))
    try:
        yield receipts
    finally:
        _CHECKLIST_WRITE_RECORDER.reset(token)


@contextmanager
def quality_pair_lock(report_path: Path) -> Iterator[None]:
    """Acquire shared exclusive coordination lock for one enclosure's quality report pair."""
    resolved = report_path.parent.resolve() / report_path.name
    if resolved.parent.parent != resolved.parent:
        lock_base = resolved.parent.parent / f".{resolved.parent.name}-{resolved.name}"
    else:
        digest = hashlib.sha256(resolved.as_posix().encode("utf-8")).hexdigest()[:16]
        lock_base = Path(tempfile.gettempdir()) / f".ar-quality-pair-{digest}"
    with exclusive_file_lock(lock_base, QUALITY_PAIR_LOCK_RESOURCE):
        yield


def _read_existing_regular_strict(path: Path) -> tuple[bytes | None, int]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except FileNotFoundError:
        return None, 0o644
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"quality artifact is not a regular file: {path}")
        handle = os.fdopen(fd, "rb")
        fd = -1
        with handle:
            data = handle.read()
        return data, (0o755 if (st.st_mode & 0o100) else 0o644)
    finally:
        if fd >= 0:
            os.close(fd)


def _write_tracked_quality_file(
    path: Path,
    text: str,
    expected_bytes: bytes,
    recorder: _ChecklistWriteRecorder | None,
) -> ChecklistWriteReceipt:
    prior, prior_mode = _read_existing_regular_strict(path)
    receipt = ChecklistWriteReceipt(path, prior, prior_mode, expected_bytes, 0o644)
    wrote = False
    try:
        atomic_write_text(path, text)
        wrote = True
    finally:
        if not wrote:
            with contextlib.suppress(OSError):
                live, live_mode = _read_existing_regular_strict(path)
                wrote = (live == expected_bytes and live_mode == 0o644) and (
                    prior != expected_bytes or prior_mode != 0o644
                )
        if wrote and recorder is not None:
            recorder.receipts.append(receipt)
    return receipt


def write_quality_pair_files(
    report_path: Path, report_text: str, attestation_text: str
) -> tuple[ChecklistWriteReceipt, ChecklistWriteReceipt]:
    """Atomically write report and attestation under lock, recording each proven write."""
    resolved_report = report_path.parent.resolve() / report_path.name
    attestation_path = resolved_report.with_name(ATTESTATION_FILE_NAME)
    report_bytes = report_text.encode("utf-8")
    att_bytes = attestation_text.encode("utf-8")
    recorder = _CHECKLIST_WRITE_RECORDER.get()
    shield_fn = recorder.shield if recorder is not None else contextlib.nullcontext
    with quality_pair_lock(resolved_report), shield_fn():
        rep_receipt = _write_tracked_quality_file(
            resolved_report, report_text, report_bytes, recorder
        )
        att_receipt = _write_tracked_quality_file(
            attestation_path, attestation_text, att_bytes, recorder
        )
    return rep_receipt, att_receipt


@dataclass(frozen=True)
class CuratorChecklist:
    report_path: Path
    repo_id: str
    code_root: Path
    onboarding_root: Path
    pair_identity: MemoryCandidatePairIdentity
    code_candidate_tree: str
    memory_candidate_tree: str
    quality: dict[str, Any]
    repair_findings: list[dict[str, Any]]
    commit_owned_findings: list[dict[str, Any]]
    missing_onboarding: dict[str, Any]
    stale_route_indexes: list[str]
    source_candidates: tuple[CuratorSourceCandidate, ...]
    drift_rows: list[dict[str, Any]]
    report_only_findings: list[dict[str, Any]]
    # ``KS-R15@v1`` §8.2's factual section input: what the curator-coherence authority currently
    # holds. It defaults to nothing recorded, so every existing caller is unchanged and the section
    # renders the explicit "none recorded" state rather than an absent heading. It is NOT an input to
    # ``actionable_count`` below -- that arithmetic reads repairable findings, missing onboarding and
    # stale route indexes only, which is §8.2's "does not fold into curatorActionableCount" enforced
    # by the shape of the function rather than by a comment.
    knowledge_review: tuple[AssessmentSummary, ...] = ()
    # MIK-R28 rule 5: the live invariants no proof entry names, for a converted memory tree only.
    # ``None`` (every unconverted tree) renders nothing, so today's checklist bytes are unchanged.
    # Like ``knowledge_review`` it is information and never an input to ``actionable_count``.
    without_proof: WithoutProof | None = None
    # The leaf's persisted MIK-R08 worklist and where it lives, shown as information. ``None`` (every
    # unconverted leaf) renders nothing. The section itself counts nothing: the mandatory gate
    # (MIK-R09) hands each open item to ``repair_findings`` as one ``knowledge-gate`` finding, and
    # that is how an open item reaches ``curator_actionable_count``.
    knowledge_worklist: Mapping[str, Any] | None = None
    knowledge_worklist_path: str | None = None


@dataclass(frozen=True)
class WithoutProof:
    """The "without proof" list: one row per invariant, and why it may be incomplete."""

    rows: tuple[dict[str, Any], ...]
    problem: str | None = None


@dataclass(frozen=True)
class _ChecklistSections:
    status: str
    repair: list[dict[str, Any]]
    missing: list[dict[str, Any]]
    stale: list[str]
    source_candidates: list[dict[str, Any]]
    commit_owned: list[dict[str, Any]]
    report_only: list[dict[str, Any]]
    knowledge_review: KnowledgeReview


def report_path_for(worktree_group: Path) -> Path:
    """Return the one curator checklist path reserved by a worktree enclosure."""
    return worktree_group / REPORT_DIRECTORY_NAME / REPORT_FILE_NAME


def split_commit_owned_findings(
    findings: list[dict[str, Any]], onboarding_root: Path
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Separate repairable findings from new-card provenance only closeout can stamp.

    Temporary base provenance already clears dirty tracked cards during the curator pass.  A
    remaining missing-provenance row is closeout-owned only when its onboarding document is not
    tracked yet; treating every row with that code as closeout-owned would hide historical debt.
    """
    tracked = _tracked_onboarding_paths(onboarding_root)
    repairable: list[dict[str, Any]] = []
    commit_owned: list[dict[str, Any]] = []
    for finding in findings:
        path = str(finding.get("path", "")).replace("\\", "/").lstrip("/")
        if finding.get("code") == PROVENANCE_MISSING and path and path not in tracked:
            commit_owned.append(finding)
        else:
            repairable.append(finding)
    return repairable, commit_owned


def curator_actionable_count(repair: int, missing: int, stale: int) -> int:
    """Return the shipped actionability formula over its exactly three terms.

    Named rather than inlined at the one place that used to compute it, so a second consumer can
    *consume* the formula instead of restating it, and the "gains no fourth term" property
    (``KS-R16@v1`` §5.3) becomes a property of one function with one definition. The three terms are
    repairable findings, missing onboarding and stale route indexes; the ``knowledgeReview`` section is
    deliberately not among them and is never an input here.
    """

    return repair + missing + stale


def _build_attestation_document(
    checklist: CuratorChecklist,
    sections: _ChecklistSections,
    report: str,
    report_path: Path,
    onboarding_root: Path,
) -> dict[str, Any]:
    actionable_count = curator_actionable_count(
        len(sections.repair), len(sections.missing), len(sections.stale)
    )
    report_sha = hashlib.sha256(report.encode("utf-8")).hexdigest()
    attestation: dict[str, Any] = {
        "schema": "ar-curator-memory-quality/v1",
        "checklistStatus": sections.status,
        "curatorActionableCount": actionable_count,
        "memoryRepairCount": len(sections.repair),
        "missingOnboardingCount": len(sections.missing),
        "staleRouteIndexCount": len(sections.stale),
        "sourceChangeCandidateCount": len(sections.source_candidates),
        "sourceChangeCandidates": [
            {
                "sourceFile": str(row.get("source_file", "")),
                "onboardingFile": str(row.get("onboarding_file", "")),
                "classification": str(row.get("classification", "")),
            }
            for row in sections.source_candidates
        ],
        "pairIdentity": checklist.pair_identity.model_dump(mode="json"),
        "onboardingRoot": onboarding_root.as_posix(),
        "reportPath": report_path.as_posix(),
        "reportSha256": report_sha,
        "measuredReportSha256": measured_report_sha256(report),
        "dependencies": memory_quality_attestation_dependencies(
            pair_identity=checklist.pair_identity,
            code_candidate_tree=checklist.code_candidate_tree,
            memory_candidate_tree=checklist.memory_candidate_tree,
            report_sha256=report_sha,
        ).model_dump(mode="json"),
    }
    return attestation


def write_curator_checklist(checklist: CuratorChecklist) -> dict[str, Any]:
    """Atomically replace the deterministic checklist and return its compact wire summary."""
    missing = sorted(
        (dict(row) for row in checklist.missing_onboarding.get("missing", [])),
        key=lambda row: (
            str(row.get("sourceFile", "")),
            str(row.get("expectedOnboarding", "")),
        ),
    )
    stale = sorted(set(checklist.stale_route_indexes))
    repair = _sorted_findings(checklist.repair_findings)
    commit_owned = _sorted_findings(checklist.commit_owned_findings)
    report_only = _sorted_findings(checklist.report_only_findings)
    source_candidates = [
        {
            "source_file": row.sourceFile,
            "onboarding_file": row.onboardingFile,
            "classification": row.classification,
        }
        for row in checklist.source_candidates
    ]
    actionable_count = curator_actionable_count(len(repair), len(missing), len(stale))
    status = "ready-for-closeout" if actionable_count == 0 else "action-required"
    sections = _ChecklistSections(
        status=status,
        repair=repair,
        missing=missing,
        stale=stale,
        source_candidates=source_candidates,
        commit_owned=commit_owned,
        report_only=report_only,
        knowledge_review=knowledge_review_section(checklist.knowledge_review),
    )
    report = _render(checklist, sections)
    report_path = checklist.report_path.parent.resolve() / checklist.report_path.name
    onboarding_root = checklist.onboarding_root.resolve()
    attestation_path = report_path.with_name(ATTESTATION_FILE_NAME)
    attestation = _build_attestation_document(
        checklist, sections, report, report_path, onboarding_root
    )
    att_text = json.dumps(attestation, sort_keys=True, separators=(",", ":")) + "\n"
    write_quality_pair_files(report_path, report, att_text)
    return {
        "reportPath": report_path.as_posix(),
        "attestationPath": attestation_path.as_posix(),
        "checklistStatus": status,
        "curatorActionableCount": actionable_count,
        "memoryRepairCount": len(repair),
        "missingOnboardingCount": len(missing),
        "staleRouteIndexCount": len(stale),
        "sourceChangeCandidateCount": len(source_candidates),
        **(
            {"invariantsWithoutProofCount": len(checklist.without_proof.rows)}
            if checklist.without_proof is not None
            else {}
        ),
        "closeoutOwnedFindingCount": len(commit_owned),
        "noteworthyFindingCount": len(report_only),
        "repairFindings": repair,
        "missingOnboardingRows": missing,
        "staleRouteIndexes": stale,
    }


def _tracked_onboarding_paths(onboarding_root: Path) -> set[str]:
    memory_root = onboarding_root.parent
    result = run_git(memory_root, ["ls-files", "-z", "--", "onboarding"])
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "git ls-files onboarding failed")
    prefix = "onboarding/"
    return {path[len(prefix) :] for path in result.stdout.split("\0") if path.startswith(prefix)}


def _sorted_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        (dict(finding) for finding in findings),
        key=lambda finding: (
            str(finding.get("check", "")),
            str(finding.get("path", "")),
            str(finding.get("code", "")),
            str(finding.get("message", "")),
        ),
    )


def _render(checklist: CuratorChecklist, sections: _ChecklistSections) -> str:
    lines = [
        "# Curator Memory Quality Checklist",
        "",
        f"- Status: **{sections.status}**",
        f"- Repository: `{_cell(checklist.repo_id)}`",
        f"- Code worktree: `{_cell(checklist.code_root.as_posix())}`",
        f"- Onboarding root: `{_cell(checklist.onboarding_root.as_posix())}`",
        f"- Pair contract: `{_cell(checklist.pair_identity.contractPath)}`",
        f"- Pair digest: `{checklist.pair_identity.contractDigest}`",
        "",
        (
            "This file is the current curator worklist. A full contract-scoped "
            "`memory_quality_check` atomically replaces it; it is not a durable task report "
            "and it is removed with the worktree enclosure."
        ),
        "",
        "## Summary",
        "",
        "| Class | Count | Gate meaning |",
        "| --- | ---: | --- |",
        f"| Repairable memory findings | {len(sections.repair)} | Must reach zero |",
        f"| Missing onboarding | {len(sections.missing)} | Must reach zero |",
        f"| Stale route indexes | {len(sections.stale)} | Must reach zero |",
        (
            f"| Source-change reconciliation candidates | {len(sections.source_candidates)} | "
            "Inspect and disposition; verification stamp clears at closeout |"
        ),
        (
            f"| Real-commit provenance findings | {len(sections.commit_owned)} | "
            "Closeout-owned; never fabricate a stamp |"
        ),
        f"| Noteworthy report-only findings | {len(sections.report_only)} | Review, not a gate |",
        (
            f"| Full quality finding count | "
            f"{int(checklist.quality.get('findingCount', 0))} | Context |"
        ),
        "",
    ]
    _append_findings(lines, "Repairable memory findings", sections.repair)
    _append_missing(lines, sections.missing)
    _append_paths(lines, "Stale route indexes", sections.stale)
    _append_drift(lines, sections.source_candidates)
    _append_drift(
        lines, checklist.drift_rows, heading="Full drift diagnostics (not candidate selection)"
    )
    _append_findings(lines, "Closeout-owned real-commit provenance", sections.commit_owned)
    _append_findings(lines, "Noteworthy report-only findings", sections.report_only)
    lines.extend(sections.knowledge_review.lines)
    if checklist.without_proof is not None:
        _append_without_proof(lines, checklist.without_proof)
    if checklist.knowledge_worklist is not None:
        lines.extend(
            knowledge_worklist_lines(
                checklist.knowledge_worklist, checklist.knowledge_worklist_path
            )
        )
    lines.extend(
        [
            "## Completion Rule",
            "",
            (
                "Rerun the same full contract-scoped `memory_quality_check` after repairs. "
                "The curator may hand off only when `curatorActionableCount` is zero and this "
                "report says `ready-for-closeout`; source-change candidates must also be "
                "explicitly dispositioned in the structured curator-coherence authority."
            ),
            "",
        ]
    )
    return "\n".join(lines)


def _append_findings(lines: list[str], heading: str, findings: list[dict[str, Any]]) -> None:
    lines.extend([f"## {heading}", ""])
    if not findings:
        lines.extend(["_None._", ""])
        return
    lines.extend(
        [
            "| Check | Path | Code | Message |",
            "| --- | --- | --- | --- |",
        ]
    )
    for finding in findings:
        lines.append(
            "| "
            + " | ".join(
                _cell(str(finding.get(key, ""))) for key in ("check", "path", "code", "message")
            )
            + " |"
        )
    lines.append("")


def _append_missing(lines: list[str], rows: list[dict[str, Any]]) -> None:
    lines.extend(["## Missing onboarding", ""])
    if not rows:
        lines.extend(["_None._", ""])
        return
    lines.extend(
        [
            "| Source | Expected onboarding | State | Note |",
            "| --- | --- | --- | --- |",
        ]
    )
    for row in rows:
        lines.append(
            "| "
            + " | ".join(
                _cell(str(row.get(key, "")))
                for key in ("sourceFile", "expectedOnboarding", "state", "note")
            )
            + " |"
        )
    lines.append("")


def _append_without_proof(lines: list[str], section: WithoutProof) -> None:
    lines.extend(
        [
            "## Invariants without proof",
            "",
            (
                "Information, not a gate (MIK-R28 rule 5): the admission rule accepts criteria "
                "other than a proving test. Tests the recorded evidence names can become proofs "
                "through the writer's `proofs` key once the curator authors each facet. Rows do "
                "not count toward `curatorActionableCount`."
            ),
            "",
        ]
    )
    if section.problem is not None:
        lines.extend([f"Incomplete: {_cell(section.problem)}", ""])
    if not section.rows:
        lines.extend(["_None._", ""])
        return
    lines.extend(
        [
            "| Invariant | Status | Record | Tests named in evidence |",
            "| --- | --- | --- | --- |",
        ]
    )
    for row in section.rows:
        tests = ", ".join(f"`{_cell(str(test))}`" for test in row.get("evidenceTests", ()))
        lines.append(
            "| "
            + " | ".join(_cell(str(row.get(key, ""))) for key in ("invariant", "status", "path"))
            + f" | {tests or '—'} |"
        )
    lines.append("")


def _append_paths(lines: list[str], heading: str, paths: list[str]) -> None:
    lines.extend([f"## {heading}", ""])
    lines.extend([*(f"- `{_cell(path)}`" for path in paths), ""] if paths else ["_None._", ""])


def _append_drift(
    lines: list[str],
    rows: list[dict[str, Any]],
    *,
    heading: str = "Source-change reconciliation candidates",
) -> None:
    lines.extend([f"## {heading}", ""])
    if not rows:
        lines.extend(["_None._", ""])
        return
    lines.extend(
        [
            (
                "The governed candidate set is derived from exact structural census. Drift diagnostics "
                "remain context and do not expand that set. Rows do not count toward `curatorActionableCount`; a dirty "
                "worktree cannot truthfully receive its final commit stamp."
            ),
            "",
            "| Onboarding | Source | Classification | Note |",
            "| --- | --- | --- | --- |",
        ]
    )
    for row in rows:
        lines.append(
            "| "
            + " | ".join(
                _cell(str(row.get(key, "")))
                for key in ("onboarding_file", "source_file", "classification", "note")
            )
            + " |"
        )
    lines.append("")


def _cell(value: str) -> str:
    return " ".join(value.split()).replace("|", "\\|")
