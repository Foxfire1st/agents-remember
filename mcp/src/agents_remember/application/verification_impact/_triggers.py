"""Per-claim formal staleness/impact trigger evaluators (triggers 1-4 and 6).

Evaluates ``code_or_anchor_changed``, ``guarantee_revised``, ``assumption_changed``,
``formal_source_changed``, and ``toolchain_changed`` against base and candidate
:class:`FormalGraphView` snapshots. Upstream BFS cascade (trigger 5) and orchestration live in
:mod:`.engine`; exception binding checks live in :mod:`._exceptions`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Final

from agents_remember.application.verification_impact._normalize import path_matches_target
from agents_remember.models.knowledge_files.formal import FormalSourceFile
from agents_remember.models.verification.graph import (
    FormalAssumptionNode,
    FormalClaimNode,
    FormalGraphView,
    FormalIncompleteDiagnostic,
    FormalPackageNode,
    FormalTriggerHit,
)
from agents_remember.models.verification.manifest import (
    ToolchainManifest,
    formal_source_closure_sha256,
)

CodeBlobResolver = Mapping[str, str | None] | Callable[[str], str | None]

_RETIRED_ASSUMPTION_STATUSES: Final = frozenset({"retired", "withdrawn", "superseded"})
_DISPUTED_ASSUMPTION_STANCES: Final = frozenset({"disputed", "withdrawn", "superseded"})


class CodeBlobLookupError(RuntimeError):
    """Raised when a candidate code blob cannot be read to verify an exception binding."""


@dataclass
class ClaimEval:
    """Mutable per-claim accumulator built during one impact analysis pass."""

    claim_id: str
    base_claim: FormalClaimNode | None
    cand_claim: FormalClaimNode | None
    triggers: list[FormalTriggerHit] = field(default_factory=list)
    incomplete: list[FormalIncompleteDiagnostic] = field(default_factory=list)
    hard_stale: bool = False
    failed: bool = False
    needs_replay: bool = False
    exception_valid: bool = False
    exception_reason: str | None = None


@dataclass(frozen=True)
class ImpactInputs:
    """Normalized base/candidate views and shared inputs for one impact analysis pass."""

    base: FormalGraphView | None
    candidate: FormalGraphView | None
    changed_paths: frozenset[str]
    manifest: ToolchainManifest | None
    code_blobs: CodeBlobResolver | None


def is_live(status: str) -> bool:
    return status != "retired"


def _pkg_refreshed(base_pkg: FormalPackageNode | None, cand_pkg: FormalPackageNode) -> bool:
    if cand_pkg.latest_run is None:
        return False
    if base_pkg is None or base_pkg.latest_run is None:
        return True
    return cand_pkg.latest_run != base_pkg.latest_run


def _record_code_trigger(ev: ClaimEval, subject: str, detail: str, *, refreshed: bool) -> None:
    ev.triggers.append(
        FormalTriggerHit(trigger="code_or_anchor_changed", subject=subject, detail=detail)
    )
    ev.needs_replay = True
    if not refreshed:
        ev.hard_stale = True


def _claim_paths(
    view: FormalGraphView | None, claim: FormalClaimNode | None
) -> tuple[set[str], set[str]]:
    if claim is None:
        return set(), set()
    scope = set(claim.code_scope)
    if view is None:
        return scope, set()
    target = view.guarantee(claim.target_id)
    anchors = set() if target is None else set(target.anchor_paths)
    return scope, anchors


def _claim_package(
    view: FormalGraphView | None, claim: FormalClaimNode | None
) -> FormalPackageNode | None:
    if view is None or claim is None:
        return None
    return view.package(claim.package_id)


def eval_code_and_anchors(ev: ClaimEval, ctx: ImpactInputs) -> None:
    base_c, cand_c = ev.base_claim, ev.cand_claim
    base_scope, base_anchors = _claim_paths(ctx.base, base_c)
    cand_scope, cand_anchors = _claim_paths(ctx.candidate, cand_c)
    cand_pkg = _claim_package(ctx.candidate, cand_c)
    base_pkg = _claim_package(ctx.base, base_c)
    refreshed = cand_pkg is not None and _pkg_refreshed(base_pkg, cand_pkg)

    matched_scope = sorted((base_scope | cand_scope) & ctx.changed_paths)
    for path in matched_scope:
        _record_code_trigger(
            ev, path, f"changed file {path} matches formal claim codeScope", refreshed=refreshed
        )

    target_id = cand_c.target_id if cand_c is not None else (base_c.target_id if base_c else "")
    for path in sorted(((base_anchors | cand_anchors) & ctx.changed_paths) - set(matched_scope)):
        _record_code_trigger(
            ev,
            path,
            f"changed file {path} matches realization/proof anchor of {target_id}",
            refreshed=refreshed,
        )

    if base_c is None or cand_c is None or not is_live(cand_c.status):
        return
    removed_scope = sorted(base_scope - cand_scope)
    for path in removed_scope:
        _record_code_trigger(
            ev,
            path,
            f"codeScope path {path} was removed between base and candidate",
            refreshed=refreshed,
        )
    for path in sorted((base_anchors - cand_anchors) - set(removed_scope)):
        _record_code_trigger(
            ev,
            path,
            f"anchor path {path} for {cand_c.target_id} was removed between base and candidate",
            refreshed=refreshed,
        )


def eval_guarantee(ev: ClaimEval, ctx: ImpactInputs) -> None:
    cand_c = ev.cand_claim
    if cand_c is None or not is_live(cand_c.status) or ctx.candidate is None:
        return
    cand_target = ctx.candidate.guarantee(cand_c.target_id)
    if cand_target is None:
        ev.incomplete.append(
            FormalIncompleteDiagnostic(
                input=f"guarantee:{cand_c.target_id}",
                detail=f"formal claim {cand_c.id} covers missing guarantee {cand_c.target_id}",
                claimId=cand_c.id,
                packageId=cand_c.package_id,
            )
        )
        return
    if not is_live(cand_target.status):
        ev.triggers.append(
            FormalTriggerHit(
                trigger="guarantee_revised",
                subject=cand_target.id,
                detail=f"covered guarantee {cand_target.id} is retired",
            )
        )
        ev.hard_stale = True
        ev.needs_replay = True
        return
    if cand_target.revision != cand_c.target_revision:
        ev.triggers.append(
            FormalTriggerHit(
                trigger="guarantee_revised",
                subject=cand_target.id,
                detail=(
                    f"covered guarantee {cand_target.id} is at revision {cand_target.revision}, "
                    f"but claim {cand_c.id} binds targetRevision {cand_c.target_revision}"
                ),
            )
        )
        ev.hard_stale = True
        ev.needs_replay = True
        return
    base_target = None if ctx.base is None else ctx.base.guarantee(cand_c.target_id)
    if base_target is None:
        return
    if (
        base_target.revision != cand_target.revision
        or base_target.content_digest != cand_target.content_digest
        or base_target.requirement_refs != cand_target.requirement_refs
    ):
        cand_pkg = ctx.candidate.package(cand_c.package_id)
        base_pkg = (
            ctx.base.package(ev.base_claim.package_id)
            if (ctx.base is not None and ev.base_claim is not None)
            else None
        )
        refreshed = cand_pkg is not None and _pkg_refreshed(base_pkg, cand_pkg)
        claim_updated = ev.base_claim is None or ev.base_claim.revision != cand_c.revision
        ev.triggers.append(
            FormalTriggerHit(
                trigger="guarantee_revised",
                subject=cand_target.id,
                detail=f"covered guarantee {cand_target.id} changed between base and candidate",
            )
        )
        ev.needs_replay = True
        if not (refreshed or claim_updated):
            ev.hard_stale = True


def _check_assumption_standing(
    ev: ClaimEval, asm_id: str, cand_asm: FormalAssumptionNode | None
) -> None:
    if cand_asm is None:
        return
    if cand_asm.status in _RETIRED_ASSUMPTION_STATUSES:
        ev.triggers.append(
            FormalTriggerHit(
                trigger="assumption_changed",
                subject=asm_id,
                detail=f"assumption {asm_id} has status {cand_asm.status!r}",
            )
        )
        ev.hard_stale = True
        ev.needs_replay = True
    elif cand_asm.current_stance in _DISPUTED_ASSUMPTION_STANCES:
        ev.triggers.append(
            FormalTriggerHit(
                trigger="assumption_changed",
                subject=asm_id,
                detail=f"assumption {asm_id} is currently {cand_asm.current_stance!r}",
            )
        )
        ev.hard_stale = True
        ev.needs_replay = True


def _check_assumption_delta(
    ev: ClaimEval,
    asm_id: str,
    base_asm: FormalAssumptionNode | None,
    cand_asm: FormalAssumptionNode | None,
    *,
    claim_updated: bool,
) -> None:
    if (
        base_asm is not None
        and cand_asm is not None
        and (
            base_asm.revision != cand_asm.revision
            or base_asm.content_digest != cand_asm.content_digest
            or base_asm.current_stance != cand_asm.current_stance
        )
    ):
        ev.triggers.append(
            FormalTriggerHit(
                trigger="assumption_changed",
                subject=asm_id,
                detail=(
                    f"assumption {asm_id} changed between base (rev {base_asm.revision}) "
                    f"and candidate (rev {cand_asm.revision})"
                ),
            )
        )
        ev.needs_replay = True
        if not claim_updated:
            ev.hard_stale = True


def _check_assumption_links(
    ev: ClaimEval,
    ctx: ImpactInputs,
    asm_id: str,
    pair: tuple[FormalAssumptionNode | None, FormalAssumptionNode | None],
    *,
    claim_updated: bool,
) -> None:
    base_asm, cand_asm = pair
    linked_paths = (set(base_asm.linked_code_paths) if base_asm is not None else set()) | (
        set(cand_asm.linked_code_paths) if cand_asm is not None else set()
    )
    matched_code = sorted(
        changed
        for changed in ctx.changed_paths
        if any(path_matches_target(changed, target) for target in linked_paths)
    )
    if matched_code:
        ev.triggers.append(
            FormalTriggerHit(
                trigger="assumption_changed",
                subject=asm_id,
                detail=f"code linked from assumption {asm_id} changed: {', '.join(matched_code)}",
            )
        )
        ev.needs_replay = True
        if not claim_updated:
            ev.hard_stale = True

    linked_records = (set(base_asm.linked_record_ids) if base_asm is not None else set()) | (
        set(cand_asm.linked_record_ids) if cand_asm is not None else set()
    )
    if ctx.base is None or ctx.candidate is None or not linked_records:
        return
    changed_recs = sorted(
        rid
        for rid in linked_records
        if ctx.base.record_revision_digest(rid) != ctx.candidate.record_revision_digest(rid)
    )
    if changed_recs:
        ev.triggers.append(
            FormalTriggerHit(
                trigger="assumption_changed",
                subject=asm_id,
                detail=f"record(s) linked from assumption {asm_id} changed: {', '.join(changed_recs)}",
            )
        )
        ev.needs_replay = True
        if not claim_updated:
            ev.hard_stale = True


def _eval_one_assumption(
    ev: ClaimEval,
    ctx: ImpactInputs,
    asm_id: str,
    *,
    claim_updated: bool,
    in_candidate: bool,
) -> None:
    base_asm = None if ctx.base is None else ctx.base.assumption(asm_id)
    cand_asm = None if ctx.candidate is None else ctx.candidate.assumption(asm_id)
    if in_candidate and cand_asm is None:
        ev.incomplete.append(
            FormalIncompleteDiagnostic(
                input=f"assumption:{asm_id}",
                detail=f"formal claim {ev.claim_id} references missing assumption {asm_id}",
                claimId=ev.claim_id,
                packageId=ev.cand_claim.package_id if ev.cand_claim is not None else None,
            )
        )
        return
    _check_assumption_standing(ev, asm_id, cand_asm)
    _check_assumption_delta(ev, asm_id, base_asm, cand_asm, claim_updated=claim_updated)
    _check_assumption_links(ev, ctx, asm_id, (base_asm, cand_asm), claim_updated=claim_updated)


def eval_assumptions(ev: ClaimEval, ctx: ImpactInputs) -> None:
    base_c, cand_c = ev.base_claim, ev.cand_claim
    base_asms = set(base_c.assumptions) if base_c is not None else set()
    cand_asms = (
        set(cand_c.assumptions) if (cand_c is not None and is_live(cand_c.status)) else set()
    )
    claim_updated = base_c is None or (cand_c is not None and cand_c.revision > base_c.revision)

    if base_c is not None and cand_c is not None and is_live(cand_c.status):
        for removed_id in sorted(base_asms - cand_asms):
            ev.triggers.append(
                FormalTriggerHit(
                    trigger="assumption_changed",
                    subject=removed_id,
                    detail=f"assumption {removed_id} was removed from claim {cand_c.id}",
                )
            )
            ev.needs_replay = True
            if not claim_updated:
                ev.hard_stale = True

    for asm_id in sorted(base_asms | cand_asms):
        _eval_one_assumption(
            ev, ctx, asm_id, claim_updated=claim_updated, in_candidate=asm_id in cand_asms
        )


def _verify_package_sources(
    ev: ClaimEval,
    ctx: ImpactInputs,
    cand_c: FormalClaimNode,
    cand_pkg: FormalPackageNode,
) -> tuple[list[FormalSourceFile], bool]:
    assert ctx.candidate is not None
    actual_entries: list[FormalSourceFile] = []
    source_mismatch = False
    for entry in cand_pkg.source_files:
        actual_sha = ctx.candidate.formal_source_sha256(entry.path)
        if actual_sha is None:
            ev.incomplete.append(
                FormalIncompleteDiagnostic(
                    input=entry.path,
                    detail=f"proof package {cand_pkg.id} source file {entry.path} is missing",
                    claimId=cand_c.id,
                    packageId=cand_pkg.id,
                )
            )
            ev.triggers.append(
                FormalTriggerHit(
                    trigger="formal_source_changed",
                    subject=entry.path,
                    detail=f"formal source file {entry.path} is missing from candidate tree",
                )
            )
            source_mismatch = True
            actual_entries.append(entry)
            continue
        if actual_sha != entry.sha256:
            ev.triggers.append(
                FormalTriggerHit(
                    trigger="formal_source_changed",
                    subject=entry.path,
                    detail=(
                        f"formal source file {entry.path} digest {actual_sha} disagrees with "
                        f"recorded {entry.sha256}"
                    ),
                )
            )
            ev.hard_stale = True
            ev.needs_replay = True
            source_mismatch = True
        actual_entries.append(FormalSourceFile(path=entry.path, sha256=actual_sha))
    return actual_entries, source_mismatch


def _eval_package_run_and_toolchain(
    ev: ClaimEval,
    ctx: ImpactInputs,
    cand_c: FormalClaimNode,
    cand_pkg: FormalPackageNode,
    closure_sha: str,
) -> None:
    run = cand_pkg.latest_run
    if run is None:
        ev.triggers.append(
            FormalTriggerHit(
                trigger="formal_source_changed",
                subject=cand_pkg.id,
                detail=f"proof package {cand_pkg.id} has no recorded latestRun evidence",
            )
        )
        ev.hard_stale = True
        ev.needs_replay = True
    else:
        if run.sourceClosureSha256 != closure_sha:
            ev.triggers.append(
                FormalTriggerHit(
                    trigger="formal_source_changed",
                    subject=cand_pkg.id,
                    detail=(
                        f"proof package {cand_pkg.id} latestRun.sourceClosureSha256 "
                        f"{run.sourceClosureSha256} != computed {closure_sha}"
                    ),
                )
            )
            ev.hard_stale = True
            ev.needs_replay = True
        if run.outcome != "passed" or not run.negativeControlPassed:
            ev.failed = True
            ev.needs_replay = True
        checked = {decl.name: decl.declarationDigest for decl in run.checkedDeclarations}
        if checked.get(cand_c.declaration_name) != cand_c.declaration_digest:
            ev.triggers.append(
                FormalTriggerHit(
                    trigger="formal_source_changed",
                    subject=cand_c.declaration_name,
                    detail=(
                        f"declaration {cand_c.declaration_name!r} digest does not match "
                        f"{cand_pkg.id}.latestRun.checkedDeclarations"
                    ),
                )
            )
            ev.hard_stale = True
            ev.needs_replay = True

    if ctx.manifest is None:
        ev.incomplete.append(
            FormalIncompleteDiagnostic(
                input="toolchain_manifest",
                detail="packaged verification toolchain manifest could not be loaded",
                claimId=cand_c.id,
                packageId=cand_pkg.id,
            )
        )
        return
    expected_res = ctx.manifest.resolutionId
    if cand_pkg.toolchain_resolution_id != expected_res:
        ev.triggers.append(
            FormalTriggerHit(
                trigger="toolchain_changed",
                subject=cand_pkg.id,
                detail=(
                    f"package {cand_pkg.id} toolchainResolutionId "
                    f"{cand_pkg.toolchain_resolution_id!r} != manifest {expected_res!r}"
                ),
            )
        )
        ev.hard_stale = True
        ev.needs_replay = True
    if run is not None and run.resolutionId != expected_res:
        ev.triggers.append(
            FormalTriggerHit(
                trigger="toolchain_changed",
                subject=cand_pkg.id,
                detail=(
                    f"package {cand_pkg.id} latestRun.resolutionId "
                    f"{run.resolutionId!r} != manifest {expected_res!r}"
                ),
            )
        )
        ev.hard_stale = True
        ev.needs_replay = True


def _compare_base_package_sources(
    ev: ClaimEval,
    base_pkg: FormalPackageNode,
    cand_pkg: FormalPackageNode,
    actual_entries: list[FormalSourceFile],
) -> None:
    base_sources = {(sf.path, sf.sha256) for sf in base_pkg.source_files}
    cand_sources = {(sf.path, sf.sha256) for sf in actual_entries}
    if base_pkg.entrypoint != cand_pkg.entrypoint or base_sources != cand_sources:
        changed = sorted(
            {sf.path for sf in base_pkg.source_files} ^ {sf.path for sf in actual_entries}
            | {sf.path for sf in actual_entries if (sf.path, sf.sha256) not in base_sources}
        )
        ev.triggers.append(
            FormalTriggerHit(
                trigger="formal_source_changed",
                subject=changed[0] if changed else cand_pkg.entrypoint,
                detail=f"proof package {cand_pkg.id} formal sources changed between base and candidate",
            )
        )
        ev.needs_replay = True
    if cand_pkg.latest_run is not None and base_pkg.latest_run != cand_pkg.latest_run:
        ev.needs_replay = True


def eval_package_sources_and_toolchain(ev: ClaimEval, ctx: ImpactInputs) -> None:
    cand_c = ev.cand_claim
    if cand_c is None or not is_live(cand_c.status) or ctx.candidate is None:
        return
    cand_pkg = ctx.candidate.package(cand_c.package_id)
    if cand_pkg is None:
        ev.incomplete.append(
            FormalIncompleteDiagnostic(
                input=f"package:{cand_c.package_id}",
                detail=f"formal claim {cand_c.id} references missing proof package {cand_c.package_id}",
                claimId=cand_c.id,
                packageId=cand_c.package_id,
            )
        )
        return
    base_pkg = None if ctx.base is None else ctx.base.package(cand_c.package_id)
    if base_pkg is None or ev.base_claim is None:
        ev.needs_replay = True

    actual_entries, source_mismatch = _verify_package_sources(ev, ctx, cand_c, cand_pkg)
    closure_sha = formal_source_closure_sha256(
        cand_pkg.entrypoint, [(sf.path, sf.sha256) for sf in actual_entries]
    )
    if base_pkg is not None:
        _compare_base_package_sources(ev, base_pkg, cand_pkg, actual_entries)
    if source_mismatch:
        ev.hard_stale = True
    _eval_package_run_and_toolchain(ev, ctx, cand_c, cand_pkg, closure_sha)
