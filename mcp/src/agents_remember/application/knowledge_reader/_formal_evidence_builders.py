"""Pure projection and aggregation helpers for :mod:`.formal_evidence`.

Kept separate from :class:`FormalEvidenceReader` orchestration so both modules remain cohesive
and well under the 650-line soft rail while sharing one single implementation of status
precedence, scope classification, and reason formatting.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any

from agents_remember.models.knowledge_files.formal import FormalSourceFile
from agents_remember.models.knowledge_files.ids import RECORD_PREFIXES
from agents_remember.models.verification.evidence import (
    FormalAssumptionEvidence,
    FormalCheckedDeclarationEvidence,
    FormalClaimEvidence,
    FormalEvidenceStatus,
    FormalExceptionEvidence,
    FormalPackageEvidence,
    FormalRunSummary,
    FormalScopeState,
    FormalTargetKind,
    GuaranteeFormalEvidence,
)
from agents_remember.models.verification.graph import (
    FormalClaimImpact,
    FormalClaimNode,
    FormalImpactTrigger,
    FormalIncompleteDiagnostic,
    FormalPackageNode,
)
from agents_remember.models.verification.manifest import (
    ToolchainManifest,
    formal_source_closure_sha256,
)

__all__ = [
    "ScopeFormalEvidence",
    "aggregate_guarantee_evidence",
    "aggregate_scope_state",
    "aggregate_status",
    "build_claimless_package_evidence",
    "build_exception_evidence",
    "claim_reasons",
    "claim_status",
    "dedup_diagnostics",
    "dedup_strings",
    "guess_guarantee_kind",
    "package_evidence",
]


@dataclass(frozen=True)
class ScopeFormalEvidence:
    """Prefiltered formal claims and assumptions for one ``view="impact"`` scope."""

    claims: tuple[FormalClaimEvidence, ...]
    assumptions: tuple[FormalAssumptionEvidence, ...]
    assumption_claims: dict[str, tuple[str, ...]]
    incomplete: tuple[FormalIncompleteDiagnostic, ...]

    def to_impact_claims(self) -> list[dict[str, Any]]:
        """Compact per-claim list preserving the ``formalClaims`` wire shape."""

        rows: list[dict[str, Any]] = []
        for item in self.claims:
            row: dict[str, Any] = {
                "id": item.claimId,
                "status": item.status,
                "packageId": item.packageId,
                "targetId": item.targetId,
                "declarationName": item.declarationName,
                "hasException": item.hasException,
            }
            if item.hasException and item.exception is not None:
                row["exceptionValid"] = item.exceptionValid
                row["exceptionReason"] = item.exception.invalidReason or item.exception.reason
            if item.triggers:
                row["triggers"] = list(dict.fromkeys(hit.trigger for hit in item.triggers))
            if item.reasons:
                row["reasons"] = list(item.reasons[:4])
            if item.uncoveredClauses:
                row["uncoveredClauses"] = list(item.uncoveredClauses[:4])
            if item.upstreamClaimIds:
                row["upstreamClaimIds"] = list(item.upstreamClaimIds[:4])
            if item.downstreamClaimIds:
                row["downstreamClaimIds"] = list(item.downstreamClaimIds[:4])
            if item.incompleteDiagnostics:
                row["incomplete"] = [
                    {"input": diag.input, "detail": diag.detail}
                    for diag in item.incompleteDiagnostics[:4]
                ]
            rows.append(row)
        return rows

    def to_impact_assumptions(self) -> list[dict[str, Any]]:
        """Compact per-assumption list for ``view="impact"``."""

        rows: list[dict[str, Any]] = []
        for item in self.assumptions:
            row = item.to_compact_dict()
            claim_ids = self.assumption_claims.get(item.id, ())
            if claim_ids:
                row["claimIds"] = list(claim_ids[:6])
            rows.append(row)
        return rows


def dedup_strings(items: Collection[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item for item in items if item))


def dedup_diagnostics(
    items: Collection[FormalIncompleteDiagnostic],
) -> tuple[FormalIncompleteDiagnostic, ...]:
    seen: set[tuple[str, str, str | None, str | None]] = set()
    ordered: list[FormalIncompleteDiagnostic] = []
    for diag in items:
        key = (diag.input, diag.detail, diag.claimId, diag.packageId)
        if key not in seen:
            seen.add(key)
            ordered.append(diag)
    return tuple(ordered)


def package_evidence(pkg: FormalPackageNode) -> FormalPackageEvidence:
    run = pkg.latest_run
    run_summary = (
        None
        if run is None
        else FormalRunSummary(
            outcome=run.outcome,
            executedAt=run.executedAt,
            resolutionId=run.resolutionId,
            sourceClosureSha256=run.sourceClosureSha256,
            emittedBendttSha256=run.emittedBendttSha256,
            kernelBinarySha256=run.kernelBinarySha256,
            negativeControlPassed=run.negativeControlPassed,
            runnerRole=run.runnerRole,
            checkedDeclarations=tuple(
                FormalCheckedDeclarationEvidence(
                    name=decl.name,
                    emittedName=decl.emittedName,
                    declarationDigest=decl.declarationDigest,
                )
                for decl in run.checkedDeclarations
            ),
        )
    )
    return FormalPackageEvidence(
        id=pkg.id,
        path=pkg.path,
        revision=pkg.revision,
        status=pkg.status,
        title=pkg.title,
        engine=pkg.engine,
        toolchainResolutionId=pkg.toolchain_resolution_id,
        entrypoint=pkg.entrypoint,
        sourceFiles=pkg.source_files,
        latestRun=run_summary,
    )


def claim_status(
    impact: FormalClaimImpact,
    extra_incomplete: tuple[FormalIncompleteDiagnostic, ...],
) -> FormalEvidenceStatus:
    if extra_incomplete or impact.incompleteDiagnostics or impact.status == "incomplete":
        return "incomplete"
    if impact.status == "pending_reviewer_replay":
        return "stale"
    return impact.status


def claim_reasons(
    impact: FormalClaimImpact,
    pkg: FormalPackageNode | None,
    extra_incomplete: tuple[FormalIncompleteDiagnostic, ...],
) -> tuple[str, ...]:
    reasons: list[str] = [hit.detail for hit in impact.triggers]
    for diag in (*extra_incomplete, *impact.incompleteDiagnostics):
        reasons.append(f"{diag.input}: {diag.detail}" if diag.input else diag.detail)
    if pkg is not None and pkg.latest_run is not None:
        if pkg.latest_run.outcome != "passed":
            reasons.append(
                f"proof package {pkg.id} latest run outcome is {pkg.latest_run.outcome!r}"
            )
        if not pkg.latest_run.negativeControlPassed:
            reasons.append(f"proof package {pkg.id} latest run failed its negative control check")
    if impact.hasException:
        if impact.exceptionValid and impact.exceptionReason:
            reasons.append(f"developer exception active: {impact.exceptionReason}")
        elif not impact.exceptionValid and impact.exceptionReason:
            reasons.append(f"developer exception invalid: {impact.exceptionReason}")
    if impact.status == "pending_reviewer_replay":
        reasons.append("formal claim awaits reviewer replay confirmation")
    return dedup_strings(reasons)


def build_exception_evidence(
    node: FormalClaimNode, impact: FormalClaimImpact
) -> FormalExceptionEvidence | None:
    exc = node.exception
    if exc is None:
        return None
    return FormalExceptionEvidence(
        claimId=node.id,
        valid=impact.exceptionValid,
        authorizer=exc.authorizer,
        task=exc.task,
        reason=exc.reason,
        recordedAt=exc.recordedAt,
        boundTargetRevision=exc.boundTargetRevision,
        invalidReason=None if impact.exceptionValid else impact.exceptionReason,
    )


def aggregate_status(
    claims: tuple[FormalClaimEvidence, ...],
    incomplete: tuple[FormalIncompleteDiagnostic, ...],
) -> FormalEvidenceStatus:
    if incomplete or any(item.status == "incomplete" for item in claims):
        return "incomplete"
    if any(item.status == "failed" for item in claims):
        return "failed"
    if any(item.status == "stale" for item in claims):
        return "stale"
    if any(item.status == "exception" for item in claims):
        return "exception"
    if claims and all(item.status == "verified" for item in claims):
        return "verified"
    return "unverified"


def aggregate_scope_state(
    status: FormalEvidenceStatus,
    claims: tuple[FormalClaimEvidence, ...],
) -> FormalScopeState:
    if status == "incomplete":
        return "unknown"
    if not claims:
        return "none"
    if any(not item.codeScope for item in claims):
        return "unknown"
    if any(item.uncoveredClauses for item in claims) or len({item.status for item in claims}) > 1:
        return "partial"
    return "declared"


def _status_counts(claims: tuple[FormalClaimEvidence, ...]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in claims:
        counts[item.status] = counts.get(item.status, 0) + 1
    return dict(sorted(counts.items()))


def _collect_triggers(claims: tuple[FormalClaimEvidence, ...]) -> tuple[FormalImpactTrigger, ...]:
    found: set[FormalImpactTrigger] = set()
    for item in claims:
        for hit in item.triggers:
            found.add(hit.trigger)
    return tuple(sorted(found))


def _collect_reasons(
    claims: tuple[FormalClaimEvidence, ...],
    target_probs: tuple[FormalIncompleteDiagnostic, ...],
) -> tuple[str, ...]:
    lines: list[str] = []
    for item in claims:
        lines.extend(item.reasons)
    for diag in target_probs:
        lines.append(f"{diag.input}: {diag.detail}" if diag.input else diag.detail)
    return dedup_strings(lines)


def _collect_chain_ids(
    claims: tuple[FormalClaimEvidence, ...],
    *,
    attr: str,
) -> tuple[str, ...]:
    direct = {item.claimId for item in claims}
    collected: set[str] = set()
    for item in claims:
        collected.update(getattr(item, attr))
    return tuple(sorted(collected - direct))


def _collect_source_paths(packages: tuple[FormalPackageEvidence, ...]) -> tuple[str, ...]:
    paths: set[str] = set()
    for pkg in packages:
        for src in pkg.sourceFiles:
            paths.add(src.path)
    return tuple(sorted(paths))


def aggregate_guarantee_evidence(
    target: tuple[str, FormalTargetKind],
    claims: tuple[FormalClaimEvidence, ...],
    *,
    target_probs: tuple[FormalIncompleteDiagnostic, ...],
    packages: tuple[FormalPackageEvidence, ...],
    assumptions: tuple[FormalAssumptionEvidence, ...],
) -> GuaranteeFormalEvidence:
    """Assemble ``GuaranteeFormalEvidence`` from evaluated claims, packages, and assumptions."""

    target_id, target_kind = target

    claim_diags: list[FormalIncompleteDiagnostic] = list(target_probs)
    uncovered: list[str] = []
    exceptions: list[FormalExceptionEvidence] = []
    for item in claims:
        claim_diags.extend(item.incompleteDiagnostics)
        uncovered.extend(item.uncoveredClauses)
        if item.exception is not None:
            exceptions.append(item.exception)
    all_incomplete = dedup_diagnostics(claim_diags)
    status = aggregate_status(claims, all_incomplete)
    pkg_ids = tuple(sorted({*(item.packageId for item in claims), *(pkg.id for pkg in packages)}))
    return GuaranteeFormalEvidence(
        targetId=target_id,
        targetKind=target_kind,
        status=status,
        scopeState=aggregate_scope_state(status, claims),
        claimCount=len(claims),
        statusCounts=_status_counts(claims),
        claimIds=tuple(item.claimId for item in claims),
        packageIds=pkg_ids,
        triggers=_collect_triggers(claims),
        reasons=_collect_reasons(claims, target_probs),
        uncoveredClauses=dedup_strings(uncovered),
        assumptions=assumptions,
        disputedAssumptionIds=tuple(item.id for item in assumptions if item.disputed),
        upstreamClaimIds=_collect_chain_ids(claims, attr="upstreamClaimIds"),
        downstreamClaimIds=_collect_chain_ids(claims, attr="downstreamClaimIds"),
        exceptions=tuple(exceptions),
        sourcePaths=_collect_source_paths(packages),
        packages=packages,
        claims=claims,
        incompleteDiagnostics=all_incomplete,
    )


def guess_guarantee_kind(target_id: str) -> str:
    return "family" if target_id.startswith(f"{RECORD_PREFIXES['family']}-") else "invariant"


def _claimless_package_sources(
    pkg: FormalPackageNode,
    source_sha_lookup: Callable[[str], str | None],
) -> tuple[
    list[FormalSourceFile],
    list[FormalIncompleteDiagnostic],
    list[FormalImpactTrigger],
    list[str],
    bool,
]:
    actual_entries: list[FormalSourceFile] = []
    diags: list[FormalIncompleteDiagnostic] = []
    triggers: list[FormalImpactTrigger] = []
    reasons: list[str] = []
    stale = False
    for entry in pkg.source_files:
        actual_sha = source_sha_lookup(entry.path)
        if actual_sha is None:
            diags.append(
                FormalIncompleteDiagnostic(
                    input=entry.path,
                    detail=f"proof package {pkg.id} source file {entry.path} is missing",
                    packageId=pkg.id,
                )
            )
            triggers.append("formal_source_changed")
            actual_entries.append(entry)
            continue
        if actual_sha != entry.sha256:
            stale = True
            triggers.append("formal_source_changed")
            reasons.append(
                f"formal source file {entry.path} digest {actual_sha} disagrees with recorded {entry.sha256}"
            )
        actual_entries.append(FormalSourceFile(path=entry.path, sha256=actual_sha))
    return actual_entries, diags, triggers, reasons, stale


def _claimless_package_run(
    pkg: FormalPackageNode,
    closure_sha: str,
    manifest: ToolchainManifest | None,
) -> tuple[list[FormalImpactTrigger], list[str], bool, bool]:
    triggers: list[FormalImpactTrigger] = []
    reasons: list[str] = []
    stale = False
    failed = False
    run = pkg.latest_run
    if run is None:
        stale = True
        triggers.append("formal_source_changed")
        reasons.append(f"proof package {pkg.id} has no recorded latestRun evidence")
    else:
        if run.sourceClosureSha256 != closure_sha:
            stale = True
            triggers.append("formal_source_changed")
            reasons.append(
                f"proof package {pkg.id} latestRun.sourceClosureSha256 disagrees with sources"
            )
        if run.outcome != "passed":
            failed = True
            reasons.append(f"proof package {pkg.id} latest run outcome is {run.outcome!r}")
        if not run.negativeControlPassed:
            failed = True
            reasons.append(f"proof package {pkg.id} latest run failed its negative control check")
    if manifest is not None and (
        pkg.toolchain_resolution_id != manifest.resolutionId
        or (run is not None and run.resolutionId != manifest.resolutionId)
    ):
        stale = True
        triggers.append("toolchain_changed")
        reasons.append(
            f"package {pkg.id} toolchain resolution disagrees with manifest {manifest.resolutionId!r}"
        )
    return triggers, reasons, stale, failed


def build_claimless_package_evidence(
    pkg: FormalPackageNode,
    *,
    source_sha_lookup: Callable[[str], str | None],
    manifest: ToolchainManifest | None,
    base_diagnostics: Collection[FormalIncompleteDiagnostic],
) -> GuaranteeFormalEvidence:
    """Evaluate a proof package that currently has zero formal claims bound to it."""

    diags = list(base_diagnostics)
    actual_entries, src_diags, src_triggers, src_reasons, src_stale = _claimless_package_sources(
        pkg, source_sha_lookup
    )
    diags.extend(src_diags)
    closure_sha = formal_source_closure_sha256(
        pkg.entrypoint, [(sf.path, sf.sha256) for sf in actual_entries]
    )
    run_triggers, run_reasons, run_stale, failed = _claimless_package_run(
        pkg, closure_sha, manifest
    )
    incomplete = dedup_diagnostics(diags)
    reasons = [
        *src_reasons,
        *run_reasons,
        *(f"{diag.input}: {diag.detail}" if diag.input else diag.detail for diag in incomplete),
    ]
    status: FormalEvidenceStatus = (
        "incomplete"
        if incomplete
        else ("failed" if failed else ("stale" if (src_stale or run_stale) else "unverified"))
    )
    return GuaranteeFormalEvidence(
        targetId=pkg.id,
        targetKind="proof_package",
        status=status,
        scopeState="unknown" if status == "incomplete" else "none",
        claimCount=0,
        statusCounts={},
        packageIds=(pkg.id,),
        triggers=tuple(sorted({*src_triggers, *run_triggers})),
        reasons=dedup_strings(reasons),
        sourcePaths=tuple(sorted(sf.path for sf in pkg.source_files)),
        packages=(package_evidence(pkg),),
        incompleteDiagnostics=incomplete,
    )
