"""One total live classifier for journal-owned protected integration refs."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from agents_remember.kernel.git_command import run_git
from agents_remember.models.lifecycles.operation import (
    IntegrationOperationAuthority,
    LifecycleOperationRecord,
    LifecycleOperationRecoveryCommits,
)


@dataclass(frozen=True)
class IntegrationRefObservation:
    """One bounded named-ref read without raw Git diagnostics or fake object ids."""

    side: Literal["code", "memory"]
    ref: str
    object_id: str | None = None
    error_type: Literal["repository-unreadable", "ref-missing", "ref-unreadable"] | None = None

    def payload(self) -> dict[str, str]:
        result = {"side": self.side, "ref": self.ref}
        if self.object_id is not None:
            result["objectId"] = self.object_id
        if self.error_type is not None:
            result["errorType"] = self.error_type
        return result


@dataclass(frozen=True)
class IntegrationRefState:
    """Exact before/intended/observed facts for both protected ref sides."""

    state: Literal["unchanged", "intended", "conflict"]
    before: dict[str, str]
    intended: dict[str, str]
    observed: dict[str, IntegrationRefObservation]

    def observed_payload(self) -> dict[str, dict[str, str]]:
        return {key: item.payload() for key, item in self.observed.items()}

    def object_id(self, key: str) -> str | None:
        item = self.observed.get(key)
        return item.object_id if item is not None else None

    def decision_payload(self) -> dict[str, object]:
        """Return the canonical public third-ref decision surface."""

        detail = (
            "a protected source ref is missing or unreadable"
            if any(item.error_type is not None for item in self.observed.values())
            else "a protected source ref has an unexpected third object"
        )
        return {
            "state": "integration-ref-conflict",
            "reason": detail,
            "summary": detail,
            "developerDecisionRequired": True,
            "decisionSurface": detail,
            "nextAction": "developer-decision",
            "expected": {"before": self.before, "intended": self.intended},
            "observed": self.observed_payload(),
        }

    def interruption_payload(self) -> dict[str, object]:
        """Return the canonical same-generation CAS interruption surface."""

        if self.state == "conflict":
            raise ValueError("a conflicting ref state is not mechanically recoverable")
        detail = "protected refs remain at accepted or intended same-generation objects"
        return {
            "state": "integration-ref-publication-interrupted",
            "refState": self.state,
            "reason": detail,
            "summary": detail,
            "nextAction": "recover",
            "expected": {"before": self.before, "intended": self.intended},
            "observed": self.observed_payload(),
        }

    def public_payload(self) -> dict[str, object]:
        """Choose the sole public payload for this exact live ref observation."""

        return self.decision_payload() if self.state == "conflict" else self.interruption_payload()


class IntegrationRefDecisionError(RuntimeError):
    """Protected-path refusal carrying the canonical live ref classification."""

    def __init__(self, classification: IntegrationRefState) -> None:
        self.classification = classification
        super().__init__(str(classification.decision_payload()["decisionSurface"]))


class IntegrationRefPublicationInterrupted(RuntimeError):
    """A protected CAS stopped in an exact same-generation recoverable state."""

    def __init__(self, classification: IntegrationRefState) -> None:
        if classification.state == "conflict":
            raise ValueError("conflicting refs are developer decisions, not interruptions")
        self.classification = classification
        super().__init__("protected refs remain mechanically recoverable")


@dataclass(frozen=True)
class IntegrationCasRecoveryFacts:
    """Explicit recovery facts for a failed protected integration compare-and-swap."""

    failed_side: Literal["code", "memory"]
    failure_kind: Literal["ref-moved", "git-refusal"]
    code_ref_landed: bool
    code_checkout_refreshed: bool
    expected: dict[str, dict[str, str]]
    observed_refs: dict[str, IntegrationRefObservation]
    git_error: str | None = None
    code_checkout_refresh_error: str | None = None

    def observed_payload(self) -> dict[str, dict[str, str]]:
        return {key: item.payload() for key, item in self.observed_refs.items()}

    def recovery_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "failedSide": self.failed_side,
            "failureKind": self.failure_kind,
            "codeRefLanded": self.code_ref_landed,
            "codeCheckoutRefreshed": self.code_checkout_refreshed,
            "expected": self.expected,
            "observed": self.observed_payload(),
        }
        if self.code_ref_landed:
            landed_code = self.expected.get("intended", {}).get("codeRef")
            if landed_code:
                payload["landedCodeCommit"] = landed_code
        if self.git_error:
            payload["gitError"] = self.git_error
        if self.code_checkout_refresh_error:
            payload["codeCheckoutRefreshError"] = self.code_checkout_refresh_error
        return payload

    def message(self) -> str:
        if self.failure_kind == "ref-moved":
            if self.failed_side == "memory":
                base = (
                    "memory integration ref moved before its compare-and-swap; retain the landed "
                    "code ref as same-generation recovery evidence"
                )
            else:
                base = "code integration ref moved before its compare-and-swap"
            return f"{base} ({self.git_error})" if self.git_error else base
        failed_key = "codeRef" if self.failed_side == "code" else "memoryRef"
        obs = self.observed_refs[failed_key]
        where = f"still at {obs.object_id}" if obs.object_id else (obs.error_type or "unreadable")
        suffix = (
            "; retain the landed code ref as same-generation recovery evidence"
            if self.code_ref_landed
            else ""
        )
        detail = self.git_error or "git update-ref refused the update"
        return (
            f"Git refused to update {self.failed_side} integration ref {obs.ref!r} "
            f"({where}): {detail}{suffix}"
        )

    def command_payload(self, *, operation: str, contract_path: Path) -> dict[str, object]:
        if self.failure_kind == "ref-moved":
            state = "integration-ref-race"
            summary = (
                "memory integration ref moved during compare-and-swap; landed code ref is "
                "retained for same-generation recovery"
                if self.code_ref_landed
                else "a protected integration ref moved during the exact ref move"
            )
        else:
            state = "integration-ref-update-refused"
            summary = self.message()
        payload: dict[str, object] = {
            "state": state,
            "summary": summary,
            "detail": self.message(),
            "failureKind": self.failure_kind,
            "codeRefLanded": self.code_ref_landed,
            "codeCheckoutRefreshed": self.code_checkout_refreshed,
            "expected": self.expected,
            "observed": self.observed_payload(),
            "recovery": self.recovery_payload(),
            "nextTool": operation,
            "nextArgs": {"contract_path": contract_path.as_posix()},
        }
        if self.git_error:
            payload["gitError"] = self.git_error
        if self.code_checkout_refresh_error:
            payload["codeCheckoutRefreshError"] = self.code_checkout_refresh_error
        return payload


@dataclass(frozen=True)
class IntegrationCasFailureContext:
    """Observed inputs for classifying a failed integration CAS ref move."""

    failed_side: Literal["code", "memory"]
    code_repo: Path
    code_branch: str
    code_before: str
    code_intended: str
    code_ref_landed: bool
    code_checkout_refreshed: bool
    memory_repo: Path | None = None
    memory_branch: str = ""
    memory_before: str = ""
    memory_intended: str = ""
    git_error: str | None = None
    code_checkout_refresh_error: str | None = None


def classify_integration_cas_failure(
    context: IntegrationCasFailureContext,
) -> IntegrationCasRecoveryFacts:
    """Re-read live protected refs after a CAS failure to distinguish movement from Git refusal."""

    before: dict[str, str] = {"codeRef": context.code_before}
    intended: dict[str, str] = {"codeRef": context.code_intended}
    observed_refs: dict[str, IntegrationRefObservation] = {
        "codeRef": _read_ref("code", context.code_repo, context.code_branch)
    }
    if context.memory_repo is not None and context.memory_branch:
        before["memoryRef"] = context.memory_before
        intended["memoryRef"] = context.memory_intended
        observed_refs["memoryRef"] = _read_ref("memory", context.memory_repo, context.memory_branch)
    failed_key = "codeRef" if context.failed_side == "code" else "memoryRef"
    expected_tip = context.code_before if context.failed_side == "code" else context.memory_before
    failed_obs = observed_refs[failed_key]
    tip_moved = (
        failed_obs.error_type is None
        and failed_obs.object_id is not None
        and failed_obs.object_id != expected_tip
    )
    failure_kind: Literal["ref-moved", "git-refusal"] = (
        "ref-moved" if tip_moved or context.git_error is None else "git-refusal"
    )
    return IntegrationCasRecoveryFacts(
        failed_side=context.failed_side,
        failure_kind=failure_kind,
        code_ref_landed=context.code_ref_landed,
        code_checkout_refreshed=context.code_checkout_refreshed,
        expected={"before": before, "intended": intended},
        observed_refs=observed_refs,
        git_error=context.git_error,
        code_checkout_refresh_error=context.code_checkout_refresh_error,
    )


def require_unchanged_integration_refs(record: LifecycleOperationRecord) -> None:
    """Require exact accepted refs for a repair operation with no intended output."""

    classification = classify_integration_refs(record)
    if classification.state != "unchanged":
        raise IntegrationRefDecisionError(classification)


def classify_integration_refs(record: LifecycleOperationRecord) -> IntegrationRefState:
    """Classify live refs for one accepted integration generation."""

    authority = record.integrationAuthority
    if authority is None:
        raise RuntimeError("integrate operation has no protected-ref authority")
    return classify_integration_authority_refs(authority, record.recoveryCommits)


def classify_integration_authority_refs(
    authority: IntegrationOperationAuthority,
    commits: LifecycleOperationRecoveryCommits | None,
) -> IntegrationRefState:
    """Classify live refs against immutable operation authority and intended commits."""

    before = {"codeRef": authority.codeSourceCommit}
    observed = {
        "codeRef": _read_ref(
            "code",
            Path(authority.codeRepository),
            authority.codeSourceBranch,
        )
    }
    if authority.memoryRepository:
        before["memoryRef"] = authority.memorySourceCommit
        observed["memoryRef"] = _read_ref(
            "memory",
            Path(authority.memoryRepository),
            authority.memorySourceBranch,
        )
    intended = (
        {
            "codeRef": commits.codeCommit,
            **({"memoryRef": commits.memoryContentCommit} if authority.memoryRepository else {}),
        }
        if commits is not None
        else {}
    )
    observed_objects = {key: item.object_id for key, item in observed.items()}
    state: Literal["unchanged", "intended", "conflict"]
    if any(item.error_type is not None for item in observed.values()):
        state = "conflict"
    elif observed_objects == before:
        state = "unchanged"
    elif intended and all(
        observed_objects[key] in {before[key], intended[key]} for key in observed
    ):
        state = "intended"
    else:
        state = "conflict"
    return IntegrationRefState(state, before, intended, observed)


def _read_ref(
    side: Literal["code", "memory"],
    repository: Path,
    branch: str,
) -> IntegrationRefObservation:
    """Read one canonical branch ref with stable failure categories only."""

    ref = branch if branch.startswith("refs/") else f"refs/heads/{branch}"
    try:
        repository_check = run_git(repository, ["rev-parse", "--git-dir"])
        if repository_check.returncode != 0:
            return IntegrationRefObservation(
                side,
                ref,
                error_type="repository-unreadable",
            )
        existence = run_git(repository, ["show-ref", "--verify", "--quiet", ref])
        if existence.returncode == 1 and not existence.stderr.strip():
            return IntegrationRefObservation(side, ref, error_type="ref-missing")
        if existence.returncode != 0:
            return IntegrationRefObservation(side, ref, error_type="ref-unreadable")
        result = run_git(repository, ["show-ref", "--verify", "--hash", ref])
    except OSError:
        return IntegrationRefObservation(
            side,
            ref,
            error_type="repository-unreadable",
        )
    if result.returncode == 0 and result.stdout.strip():
        return IntegrationRefObservation(side, ref, object_id=result.stdout.strip())
    return IntegrationRefObservation(
        side,
        ref,
        error_type="ref-unreadable",
    )
