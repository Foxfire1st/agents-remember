"""``FormalException`` scope, assumption, and target-revision binding verification."""

from __future__ import annotations

from collections.abc import Mapping

from agents_remember.application.verification_impact._normalize import normalize_path
from agents_remember.application.verification_impact._triggers import (
    ClaimEval,
    CodeBlobLookupError,
    CodeBlobResolver,
    ImpactInputs,
    is_live,
)
from agents_remember.models.knowledge_files.formal import FormalException
from agents_remember.models.verification.graph import (
    FormalClaimNode,
    FormalIncompleteDiagnostic,
)


def _resolve_blob(resolver: CodeBlobResolver, path: str) -> str | None:
    if isinstance(resolver, Mapping):
        return resolver.get(path)
    return resolver(path)


def _check_exception_target(
    cand_c: FormalClaimNode, exc: FormalException, ctx: ImpactInputs
) -> str | None:
    assert ctx.candidate is not None
    cand_target = ctx.candidate.guarantee(cand_c.target_id)
    if cand_target is None:
        return f"covered target {cand_c.target_id} is missing"
    if not is_live(cand_target.status):
        return f"covered target {cand_c.target_id} is retired"
    if cand_target.revision != exc.boundTargetRevision:
        return (
            f"exception boundTargetRevision {exc.boundTargetRevision} != "
            f"current {cand_target.id} revision {cand_target.revision}"
        )
    return None


def _check_exception_assumptions(
    ev: ClaimEval, cand_c: FormalClaimNode, exc: FormalException, ctx: ImpactInputs
) -> str | None:
    assert ctx.candidate is not None
    claim_asms = set(cand_c.assumptions)
    bound_asms = set(exc.boundAssumptionRevisions)
    if claim_asms != bound_asms:
        return (
            f"exception boundAssumptionRevisions keys {sorted(bound_asms)} != "
            f"claim assumptions {sorted(claim_asms)}"
        )
    for asm_id in sorted(claim_asms):
        asm_node = ctx.candidate.assumption(asm_id)
        if asm_node is None:
            ev.incomplete.append(
                FormalIncompleteDiagnostic(
                    input=f"assumption:{asm_id}",
                    detail=f"cannot verify exception binding: assumption {asm_id} is missing",
                    claimId=cand_c.id,
                    packageId=cand_c.package_id,
                )
            )
            return "__incomplete__"
        expected_rev = exc.boundAssumptionRevisions[asm_id]
        if asm_node.revision != expected_rev:
            return (
                f"exception boundAssumptionRevisions[{asm_id!r}]={expected_rev} != "
                f"current revision {asm_node.revision}"
            )
    return None


def _check_exception_code_blobs(
    ev: ClaimEval, cand_c: FormalClaimNode, exc: FormalException, ctx: ImpactInputs
) -> str | None:
    claim_scope = set(cand_c.code_scope)
    bound_scope = {normalize_path(p): blob for p, blob in exc.boundCodeScopeBlobs.items()}
    if claim_scope != set(bound_scope):
        return (
            f"exception boundCodeScopeBlobs paths {sorted(bound_scope)} != "
            f"claim codeScope {sorted(claim_scope)}"
        )
    if not claim_scope:
        return None
    if ctx.code_blobs is None:
        ev.incomplete.append(
            FormalIncompleteDiagnostic(
                input=f"code_blobs:{cand_c.id}",
                detail=(
                    f"cannot verify exception boundCodeScopeBlobs for {cand_c.id}: "
                    "no candidate code tree was provided"
                ),
                claimId=cand_c.id,
                packageId=cand_c.package_id,
            )
        )
        return "__incomplete__"
    for path in sorted(claim_scope):
        try:
            actual_blob = _resolve_blob(ctx.code_blobs, path)
        except (CodeBlobLookupError, OSError, RuntimeError, ValueError) as error:
            ev.incomplete.append(
                FormalIncompleteDiagnostic(
                    input=f"code_blob:{path}",
                    detail=f"cannot read candidate code blob for {path}: {error}",
                    claimId=cand_c.id,
                    packageId=cand_c.package_id,
                )
            )
            return "__incomplete__"
        expected_blob = bound_scope[path]
        if actual_blob is None or actual_blob != expected_blob:
            return (
                f"exception boundCodeScopeBlobs[{path!r}]={expected_blob} != "
                f"candidate blob {actual_blob or 'absent'}"
            )
    return None


def eval_exception_binding(ev: ClaimEval, ctx: ImpactInputs) -> None:
    cand_c = ev.cand_claim
    if cand_c is None or not is_live(cand_c.status) or cand_c.exception is None:
        return
    if ctx.candidate is None:
        return
    exc = cand_c.exception
    for reason in (
        _check_exception_target(cand_c, exc, ctx),
        _check_exception_assumptions(ev, cand_c, exc, ctx),
        _check_exception_code_blobs(ev, cand_c, exc, ctx),
    ):
        if reason is not None:
            if reason != "__incomplete__":
                ev.exception_valid = False
                ev.exception_reason = reason
            return
    ev.exception_valid = True
    ev.exception_reason = exc.reason
