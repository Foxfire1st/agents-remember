"""The run-level records a curated pipeline keeps: alignment, downgrades, drops and the summary.

These are the durable observation shapes of a run. A dropped chunk and a downgraded quote are
recorded, never silently repaired: the summary counts them so a receipt can say what the run
gave up on, and a caller can decide whether the result is still usable.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final, Literal

from agents_remember.models.curation_pipeline.kinds import StopReason

Stage1CardAction = Literal["unchanged", "update", "create", "delete"]
STAGE1_DELETED_UNCARDED_RULE: Final[str] = "stage1_deleted_uncarded_no_impact.v1"
STAGE1_DELETED_UNCARDED_PHASE: Final[str] = "stage1_deleted_uncarded"
_ONBOARDING_PREFIX: Final[str] = "onboarding:"
_HEX_LOWER: Final[frozenset[str]] = frozenset("0123456789abcdef")
_SCOPED_ACTION_ALLOW: Final[dict[str, frozenset[Stage1CardAction]]] = {
    "scoped_edit": frozenset(("unchanged", "update", "create")),
    "scoped_note_only": frozenset(("unchanged", "update")),
}


class PathLstatState(StrEnum):
    """Confinement-checked non-symlink-following ``lstat`` result for one relative path."""

    ABSENT = "absent"
    REGULAR_FILE = "regular_file"
    NON_REGULAR = "non_regular"
    UNCONFINED_OR_ERROR = "unconfined_or_error"


class CardPresence(StrEnum):
    """Three-state presence classification of a card markdown file under ``memory_root``."""

    ABSENT = "absent"
    REGULAR_FILE = "regular_file"
    NON_REGULAR_OR_ERROR = "non_regular_or_error"


class ScopeActionKind(StrEnum):
    """Normal Stage 1 pass vs scoped repair directive narrowing."""

    NORMAL = "normal"
    SCOPED_EDIT = "scoped_edit"
    SCOPED_NOTE_ONLY = "scoped_note_only"


@dataclass(frozen=True, slots=True)
class Stage1TargetObs:
    """Pure finite observation table input for Stage 1 short-circuit and ``allowed_actions``."""

    is_overview: bool
    card_state: CardPresence
    sidecar_absent: bool
    memory_pair_other_side: bool = False
    has_ref_anchor_entry: bool = False
    sidecar_unreadable: bool = False
    counted_card_change: bool = False
    has_required_stale_refs: bool = False
    has_bound_sources: bool = False
    all_sources_bundle_deleted: bool = False
    all_sources_lstat_absent: bool = False
    source_live_regular: bool = False
    rename_or_mixed_group: bool = False
    scope_kind: ScopeActionKind = ScopeActionKind.NORMAL


def should_short_circuit_deleted_uncarded(obs: Stage1TargetObs) -> bool:
    """Pure finite short-circuit predicate: 0 LLM calls iff every deletion/absence guard holds."""
    return (
        obs.scope_kind is ScopeActionKind.NORMAL
        and not obs.is_overview
        and obs.card_state is CardPresence.ABSENT
        and obs.sidecar_absent
        and not obs.memory_pair_other_side
        and not obs.has_ref_anchor_entry
        and not obs.sidecar_unreadable
        and not obs.counted_card_change
        and not obs.has_required_stale_refs
        and obs.has_bound_sources
        and obs.all_sources_bundle_deleted
        and obs.all_sources_lstat_absent
        and not obs.source_live_regular
        and not obs.rename_or_mixed_group
    )


def derive_allowed_actions(obs: Stage1TargetObs) -> tuple[Stage1CardAction, ...]:
    """Pure finite ``allowed_actions`` policy preserving overview delete and non-emptiness."""
    if obs.card_state is CardPresence.REGULAR_FILE:
        base: tuple[Stage1CardAction, ...] = ("unchanged", "update", "delete")
    else:
        can_create = (
            obs.card_state is CardPresence.ABSENT
            and obs.sidecar_absent
            and (
                obs.is_overview or (obs.source_live_regular and not obs.all_sources_bundle_deleted)
            )
        )
        base = ("unchanged", "create") if can_create else ("unchanged",)
    allowed = _SCOPED_ACTION_ALLOW.get(obs.scope_kind.value)
    scoped: tuple[Stage1CardAction, ...] = (
        tuple(a for a in base if a in allowed) if allowed is not None else base
    )
    if obs.has_required_stale_refs:
        active: tuple[Stage1CardAction, ...] = tuple(a for a in scoped if a != "unchanged")
        if active:
            return active
    return scoped


class ProvenanceItemKind(StrEnum):
    """Closed item kinds tracked by ``ProvenanceLedger``."""

    ENTRY = "entry"
    RECORD = "record"
    HISTORY = "history"


@dataclass(frozen=True, slots=True)
class DeterministicOrigin:
    """Typed deterministic provenance origin for narrow allowlisted 0-LLM emissions."""

    rule: str
    phase: str
    subject: str
    evidence_digest: str

    def to_document(self) -> dict[str, str]:
        return {
            "rule": self.rule,
            "phase": self.phase,
            "subject": self.subject,
            "evidenceDigest": self.evidence_digest,
        }

    @classmethod
    def from_document(cls, raw: Any) -> DeterministicOrigin | None:
        if not isinstance(raw, Mapping):
            return None
        rule = str(raw.get("rule") or "").strip()
        phase = str(raw.get("phase") or "").strip()
        subject = str(raw.get("subject") or "").strip()
        digest = str(raw.get("evidenceDigest") or raw.get("evidence_digest") or "").strip()
        if not (rule or phase or subject or digest):
            return None
        return cls(rule=rule, phase=phase, subject=subject, evidence_digest=digest)


@dataclass(frozen=True, slots=True)
class ProvenanceItem:
    """One handoff item's provenance binding to an LLM call or allowlisted deterministic rule."""

    item_kind: str
    item_key: str
    source_call_id: str
    phase: str
    prompt_sha256: str
    model_reasoning: str = ""
    parent_call_ids: tuple[str, ...] = ()
    deterministic: DeterministicOrigin | None = None

    def to_document(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "itemKind": self.item_kind,
            "itemKey": self.item_key,
            "phase": self.phase,
            "sourceCallId": self.source_call_id,
            "promptSha256": self.prompt_sha256,
            "modelReasoning": self.model_reasoning,
            "parentCallIds": list(self.parent_call_ids),
        }
        if self.deterministic is not None:
            doc["deterministicOrigin"] = self.deterministic.to_document()
        return doc


@dataclass(frozen=True, slots=True)
class DispositionFlipRecord:
    """Telemetry record emitted whenever a repair or rejudgment changes a history disposition."""

    phase: str
    subject: str
    before_disposition: str
    after_disposition: str
    trigger: str
    fresh_call_id: str
    fresh_prompt_sha256: str

    def to_document(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "subject": self.subject,
            "trigger": self.trigger,
            "beforeDisposition": self.before_disposition,
            "afterDisposition": self.after_disposition,
            "freshCallId": self.fresh_call_id,
            "freshPromptSha256": self.fresh_prompt_sha256,
        }


@dataclass(frozen=True, slots=True)
class ProvenanceAdmissionObs:
    """Pure finite observation for ``ProvenanceLedger.verify_handoff_coverage`` admission."""

    item_kind: ProvenanceItemKind
    has_provenance_item: bool
    logged_call_present: bool
    has_source_call_id: bool
    key_is_onboarding: bool
    has_deterministic_origin: bool
    deterministic_rule_ok: bool
    deterministic_phase_ok: bool
    deterministic_subject_matches: bool
    deterministic_evidence_valid: bool
    history_disposition_no_impact: bool


def is_valid_evidence_digest(digest: str) -> bool:
    """Return True iff ``digest`` is a lowercase ``sha256:<64hex>`` string (0 regexes)."""
    if not digest.startswith("sha256:"):
        return False
    body = digest[7:]
    return len(body) == 64 and all(ch in _HEX_LOWER for ch in body)


def deterministic_provenance_exempt(obs: ProvenanceAdmissionObs) -> bool:
    """Narrow allowlist exempting a Stage 1 deleted-uncarded no_impact trace from LLM calls."""
    return (
        obs.has_provenance_item
        and obs.item_kind is ProvenanceItemKind.HISTORY
        and obs.key_is_onboarding
        and obs.has_deterministic_origin
        and not obs.has_source_call_id
        and obs.deterministic_rule_ok
        and obs.deterministic_phase_ok
        and obs.deterministic_subject_matches
        and obs.deterministic_evidence_valid
        and obs.history_disposition_no_impact
    )


def provenance_item_admitted(obs: ProvenanceAdmissionObs) -> bool:
    """Total finite admission predicate enforcing strict coverage even when 0 LLM calls ran."""
    if not obs.has_provenance_item:
        return False
    if obs.has_deterministic_origin:
        return deterministic_provenance_exempt(obs)
    return obs.has_source_call_id and obs.logged_call_present


def build_provenance_admission_obs(
    kind: str,
    key: str,
    item: ProvenanceItem | None,
    logged_call_ids: set[str] | frozenset[str],
    history_disposition: str = "",
) -> ProvenanceAdmissionObs:
    """Project runtime handoff/provenance values into ``ProvenanceAdmissionObs``."""
    pkind = ProvenanceItemKind(kind)
    is_onb = key.startswith(_ONBOARDING_PREFIX) and len(key) > len(_ONBOARDING_PREFIX)
    if item is None:
        return ProvenanceAdmissionObs(
            item_kind=pkind,
            has_provenance_item=False,
            logged_call_present=False,
            has_source_call_id=False,
            key_is_onboarding=is_onb,
            has_deterministic_origin=False,
            deterministic_rule_ok=False,
            deterministic_phase_ok=False,
            deterministic_subject_matches=False,
            deterministic_evidence_valid=False,
            history_disposition_no_impact=history_disposition == "no_impact",
        )
    cid = item.source_call_id.strip()
    det = item.deterministic
    return ProvenanceAdmissionObs(
        item_kind=pkind,
        has_provenance_item=True,
        logged_call_present=bool(cid) and cid in logged_call_ids,
        has_source_call_id=bool(cid),
        key_is_onboarding=is_onb,
        has_deterministic_origin=det is not None,
        deterministic_rule_ok=det is not None and det.rule == STAGE1_DELETED_UNCARDED_RULE,
        deterministic_phase_ok=(
            det is not None
            and det.phase == STAGE1_DELETED_UNCARDED_PHASE
            and item.phase == STAGE1_DELETED_UNCARDED_PHASE
        ),
        deterministic_subject_matches=det is not None and det.subject == key,
        deterministic_evidence_valid=det is not None
        and is_valid_evidence_digest(det.evidence_digest),
        history_disposition_no_impact=history_disposition == "no_impact",
    )


@dataclass(frozen=True, slots=True)
class DeterministicAlignmentRecord:
    """How one chunk's source anchor was aligned without a model's help.

    ``strategy`` names the deterministic rule that found the span (for example an exact quote
    match); ``aligned`` is false when no rule found one, and the chunk then needs a model pass
    or a downgrade. ``source_span`` is the half-open character range in the source when known.
    """

    chunk_id: str
    strategy: str
    aligned: bool
    source_span: tuple[int, int] | None = None


@dataclass(frozen=True, slots=True)
class QuoteDowngradeRecord:
    """One requested verbatim quote that could not be kept and what replaced it.

    ``reason`` is the deterministic finding that forced the downgrade; ``replacement_text`` is
    the text the run published instead, and ``kept`` says whether any part of the quote
    survived verbatim.
    """

    chunk_id: str
    quote: str
    replacement_text: str
    reason: str
    kept: bool = False


@dataclass(frozen=True, slots=True)
class DroppedChunkError:
    """One chunk the run could not carry, and whether that ends the run.

    ``fatal`` marks a chunk whose loss invalidates the run's output; a non-fatal drop is
    counted in the summary and the run continues. ``detail`` names the failing rule or error.
    """

    chunk_id: str
    reason: str
    detail: str | None = None
    fatal: bool = False


@dataclass(frozen=True, slots=True)
class PipelineRunSummary:
    """What one pipeline run did, in the counts a receipt reports.

    ``stop_reason`` is the run's single end word. The counts are measured by the run itself;
    ``profile`` names the ``orchestration.curatorPipeline`` profile the run resolved, or ``None``
    when the run used no backend.
    """

    stop_reason: StopReason
    phases_completed: tuple[str, ...] = ()
    profile: str | None = None
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    elapsed_seconds: float = 0.0
    dropped_chunks: int = 0
    quote_downgrades: int = 0
    alignment_records: tuple[DeterministicAlignmentRecord, ...] = field(default_factory=tuple)
