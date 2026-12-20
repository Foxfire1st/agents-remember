"""Canonical JSON-pipeline system contract, closed AR vocabularies, and 4-stage prompt builders.

Every closed vocabulary in the system contract is generated directly from Agents Remember's
canonical ``models/`` Literal and constant definitions (never hand-copied prose) so contract
drift is caught immediately by unit tests. One shared scrubber (``sanitize_prompt_value``)
normalizes host paths, temp roots, digests, and timestamps across all prompts.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, get_args

from agents_remember.application.knowledge_writer.handoff import WRITER_OWNED_FIELDS
from agents_remember.application.knowledge_writer.record_keep import KEEPABLE_FIELDS
from agents_remember.application.knowledge_writer.stands_on_patch import (
    ANCHOR_INNER_KEYS,
    ANCHOR_TARGET_KEYS,
    FILE_TARGET_KEYS,
    RECORD_TARGET_KEYS,
)
from agents_remember.application.knowledge_writer.stands_on_patch import (
    STANDS_ON_PATCH_KEYS as _AR_STANDS_ON_PATCH_KEYS,
)
from agents_remember.models.knowledge.effect import ADMITTED_EFFECT_LABELS
from agents_remember.models.knowledge_files.history import (
    FAMILY_DISPOSITIONS,
    INVARIANT_DISPOSITIONS,
    MEMBERSHIP_DISPOSITIONS,
    ONBOARDING_DISPOSITIONS,
    PLANNED_DISPOSITIONS,
    RECONSIDER_DISPOSITIONS,
    RECORD_DISPOSITIONS,
    RECORD_ROW_PREFIXES,
    FamilyRow,
    PlannedRef,
)
from agents_remember.models.knowledge_files.history_consolidation import (
    CONSOLIDATION_DISPOSITIONS,
)
from agents_remember.models.knowledge_files.records import WEAKNESS_KINDS
from agents_remember.models.knowledge_files.shapes import (
    DecisionCriterion,
    FamilyCriterion,
    InvariantCriterion,
    LineRangeLocator,
    RequirementReference,
    SymbolLocator,
    WholeFileLocator,
)
from agents_remember.models.knowledge_files.sidecars import RealizationRole
from agents_remember.models.lifecycles.curator_coherence import CuratorDisposition

from .card_editor import HeadingSection
from .config import STRICT_HANDOFF_KEYS

INVARIANT_CRITERIA: Final[tuple[str, ...]] = tuple(get_args(InvariantCriterion))
PLANNED_REF_KEYS: Final[tuple[str, ...]] = tuple(PlannedRef.model_fields)
REQUIREMENT_REFERENCE_FIELDS: Final[tuple[str, ...]] = tuple(RequirementReference.model_fields)
REQUIREMENT_REFERENCE_SHAPE: Final[str] = (
    "{" + ", ".join(f'"{k}": "..."' for k in REQUIREMENT_REFERENCE_FIELDS) + "}"
)
BECAUSE_FIELD_NOTE: Final[str] = (
    "`history_row.because` is OPTIONAL and accepts ONLY a non-empty list of `DEC-XXXXXX` "
    f"IDs or `RequirementReference` objects ({REQUIREMENT_REFERENCE_SHAPE}) — NEVER put "
    "prose in `because` (put prose explanations in `reason`).\n"
)
FAMILY_NO_BECAUSE_NOTE: Final[str] = (
    "OMIT `because` on `FAM-*` rows (put prose in `reason`)."
    if "because" not in FamilyRow.model_fields
    else ""
)
SOURCE_LOCATOR_SHAPES: Final[tuple[dict[str, Any], ...]] = (
    {
        "kind": SymbolLocator.model_fields["kind"].default,
        next(k for k in SymbolLocator.model_fields if k != "kind"): "<symbol>",
    },
    {
        "kind": LineRangeLocator.model_fields["kind"].default,
        **{k: 1 for k in LineRangeLocator.model_fields if k != "kind"},
    },
    {"kind": WholeFileLocator.model_fields["kind"].default},
)
FAMILY_CRITERIA: Final[tuple[str, ...]] = tuple(get_args(FamilyCriterion))
_STATEMENT_KEEP_FIELD: Final[str] = next(
    f for f in sorted(KEEPABLE_FIELDS["invariant"]) if f == "statement"
)
_LOCATOR_SHAPES_TEXT: Final[str] = " | ".join(
    json.dumps(s, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    for s in SOURCE_LOCATOR_SHAPES
)
_STANDS_ON_WRITER_CAPTURED: Final[frozenset[str]] = frozenset({"blob", "content", "revision"})
_STANDS_ON_FILE_SHAPE: Final[dict[str, Any]] = {
    k: ("file" if k == "kind" else "<repo-rel>" if k == "path" else "<optional-heading>")
    for k in sorted(FILE_TARGET_KEYS - _STANDS_ON_WRITER_CAPTURED, key=lambda s: (s != "kind", s))
    if k != "heading"
}
_STANDS_ON_ANCHOR_INNER_SHAPE: Final[dict[str, Any]] = {
    k: ("<repo-rel>" if k == "path" else "<locator>")
    for k in sorted(ANCHOR_INNER_KEYS - _STANDS_ON_WRITER_CAPTURED, key=lambda s: (s != "path", s))
}
_STANDS_ON_ANCHOR_SHAPE: Final[dict[str, Any]] = {
    k: ("anchor" if k == "kind" else _STANDS_ON_ANCHOR_INNER_SHAPE)
    for k in sorted(ANCHOR_TARGET_KEYS - _STANDS_ON_WRITER_CAPTURED, key=lambda s: (s != "kind", s))
    if k != "heading"
}
_STANDS_ON_RECORD_SHAPE: Final[dict[str, Any]] = {
    k: ("record" if k == "kind" else "<REC-ID>")
    for k in sorted(RECORD_TARGET_KEYS - _STANDS_ON_WRITER_CAPTURED, key=lambda s: (s != "kind", s))
    if k != "heading"
}
STANDS_ON_LINK_SHAPES_NOTE: Final[str] = (
    "Every link descriptor across `stands_on_patch` (`add`, `remove`, `update.old`, `update.new`) "
    "MUST use one of the 3 canonical AR shapes (optional `heading`; omit writer-captured "
    f"{sorted(_STANDS_ON_WRITER_CAPTURED)}): "
    f"{json.dumps(_STANDS_ON_FILE_SHAPE, separators=(',', ':'))} | "
    f"{json.dumps(_STANDS_ON_ANCHOR_SHAPE, separators=(',', ':'))} | "
    f"{json.dumps(_STANDS_ON_RECORD_SHAPE, separators=(',', ':'))} "
    '(for a whole-file link use `kind: "file"` — NEVER `{"kind":"anchor","path":"..."}`; '
    'for `kind: "anchor"`, ALWAYS nest `path` and `locator` inside `"anchor": {...}` and '
    f"NEVER place `path` or `locator` at top level; `locator` in {_LOCATOR_SHAPES_TEXT}).\n"
)
ENTRY_KEEP_NOTE: Final[str] = (
    f'Any `entries[]` item MUST carry `"id"`, `"{_STATEMENT_KEEP_FIELD}"` (for a `changed` or '
    f'newly authored invariant) OR `"keep": ["{_STATEMENT_KEEP_FIELD}"]` (for `attach` / '
    "`extended` keeping the stored statement unchanged — NEVER both), "
    '`"target": [{"path": "<repo-rel>", "locator": <locator>, '
    '"rationale": "<why this target carries the guarantee>"}]` '
    '(or entry-level `"realization_rationale"`; `locator` in '
    f'{_LOCATOR_SHAPES_TEXT}), and `"proofs": [{{"test": "<verified_test_nodeid>", '
    '"facet": "<short description of what this test proves>"}]` (never bare strings).\n'
)
DECISION_CRITERIA: Final[tuple[str, ...]] = tuple(get_args(DecisionCriterion))
REALIZATION_ROLES: Final[tuple[str, ...]] = tuple(get_args(RealizationRole))
CURATOR_DISPOSITIONS: Final[tuple[str, ...]] = tuple(get_args(CuratorDisposition))
LEAF_INVARIANT_DISPOSITIONS: Final[tuple[str, ...]] = tuple(
    d for d in INVARIANT_DISPOSITIONS if d not in CONSOLIDATION_DISPOSITIONS
)
LEAF_FAMILY_DISPOSITIONS: Final[tuple[str, ...]] = tuple(
    d for d in FAMILY_DISPOSITIONS if d not in CONSOLIDATION_DISPOSITIONS
)
COVERS_DISCRIMINATOR_KEYS: Final[tuple[str, str]] = ("id", "handoff")
STANDS_ON_PATCH_KEYS: Final[tuple[str, ...]] = tuple(
    sorted(_AR_STANDS_ON_PATCH_KEYS, key=lambda k: (k != "keep_unchanged", k))
)

#: Exact AR model vocabularies mirrored into the canonical system contract.
CANONICAL_VOCABULARIES: Final[dict[str, tuple[str, ...]]] = {
    "effect_labels": tuple(ADMITTED_EFFECT_LABELS),
    "invariant_dispositions": tuple(INVARIANT_DISPOSITIONS),
    "family_dispositions": tuple(FAMILY_DISPOSITIONS),
    "onboarding_dispositions": tuple(ONBOARDING_DISPOSITIONS),
    "membership_dispositions": tuple(MEMBERSHIP_DISPOSITIONS),
    "record_dispositions": tuple(RECORD_DISPOSITIONS),
    "planned_dispositions": tuple(PLANNED_DISPOSITIONS),
    "reconsider_dispositions": tuple(RECONSIDER_DISPOSITIONS),
    "invariant_criteria": INVARIANT_CRITERIA,
    "family_criteria": FAMILY_CRITERIA,
    "decision_criteria": DECISION_CRITERIA,
    "realization_roles": REALIZATION_ROLES,
    "weakness_kinds": tuple(WEAKNESS_KINDS),
    "curator_dispositions": CURATOR_DISPOSITIONS,
    "writer_owned_fields": tuple(sorted(WRITER_OWNED_FIELDS)),
    "covers_keys": COVERS_DISCRIMINATOR_KEYS,
    "stands_on_patch_keys": STANDS_ON_PATCH_KEYS,
    "handoff_keys": STRICT_HANDOFF_KEYS,
}

_ABS_PATH_RE = re.compile(
    r"(?:(?:/(?:tmp|var/tmp|private/tmp|home|Users|mnt/[a-z])[^\s\"'`,;})\]]+)|"
    r"(?:[A-Za-z]:\\[^\s\"'`,;})\]]+))"
)
_HEX64_RE = re.compile(r"(?<!hunk:)(?<!hunk:sha256:)\b(?:sha256:)?[0-9a-f]{64}\b")
_HEX40_RE = re.compile(r"\b[0-9a-f]{40}\b")
_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\b")
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE
)
_VERBATIM_PROMPT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "existing_markdown",
        "source_diffs",
        "document_body",
        "diff",
        "record",
        "base",
        "statement",
        "title",
        "scope",
        "id",
        "subject",
        "new_invariant_entry",
        "sidecar_references",
        "existing_stands_on",
        "candidate_families",
    }
)


def _sort_verbatim_value(value: Any) -> Any:
    """Recursively sort dict keys deterministically without regex-scrubbing verbatim content."""
    if isinstance(value, (list, tuple)):
        return [_sort_verbatim_value(item) for item in value]
    if isinstance(value, Mapping):
        return {
            str(k): _sort_verbatim_value(v)
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
        }
    return value


def compact_json(value: Any) -> str:
    """Deterministic compact JSON with sorted object keys for byte-identical prompts."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def refusal_with_got(message: str, *, field: str, value: Any) -> str:
    """Append a compact ``(got <field>=<json>)`` snippet to a validation refusal."""
    return f"{message} (got {field}={compact_json(value)})"


def sanitize_prompt_text(text: str, *, strip_roots: Sequence[str] = ()) -> str:
    """Scrub host temp/worktree paths, digests, UUIDs, and timestamps from prompt strings."""
    cleaned = text
    for root in sorted({r.rstrip("/") for r in strip_roots if r}, key=len, reverse=True):
        cleaned = cleaned.replace(root, "<root>")
    cleaned = _ABS_PATH_RE.sub("<path>", cleaned)
    cleaned = _ISO_TS_RE.sub("<timestamp>", cleaned)
    cleaned = _UUID_RE.sub("<uuid>", cleaned)
    cleaned = _HEX64_RE.sub("<sha256>", cleaned)
    cleaned = _HEX40_RE.sub("<sha1>", cleaned)
    return cleaned


def sanitize_prompt_value(value: Any, *, strip_roots: Sequence[str] = ()) -> Any:
    """Recursively scrub paths, digests, UUIDs, and timestamps across JSON-like values."""
    if isinstance(value, str):
        return sanitize_prompt_text(value, strip_roots=strip_roots)
    if isinstance(value, list):
        return [sanitize_prompt_value(item, strip_roots=strip_roots) for item in value]
    if isinstance(value, tuple):
        return [sanitize_prompt_value(item, strip_roots=strip_roots) for item in value]
    if isinstance(value, Mapping):
        return {
            str(k): (
                _sort_verbatim_value(v)
                if str(k) in _VERBATIM_PROMPT_KEYS
                else sanitize_prompt_value(v, strip_roots=strip_roots)
            )
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
        }
    return value


def build_system_contract() -> str:
    """Build the canonical ~1.5K-2.5K-token JSON-pipeline system contract from AR models."""
    v = CANONICAL_VOCABULARIES
    return (
        "You are an Agents Remember guided curation worker operating inside an automated JSON\n"
        "pipeline. Reply with ONE strict JSON object only: no prose outside JSON, no markdown\n"
        "fences, no tool calls, and no file edits. Every closed vocabulary below is authoritative.\n\n"
        "## 1. Handoff Top-Level Shape\n"
        f"- Strict keys: {json.dumps(list(v['handoff_keys']))}.\n"
        "- Never emit metadata keys (`source_call_id`, `prompt_sha256`, `_provenance`).\n\n"
        "## 2. Closed Vocabularies (Authoritative from AR Models)\n"
        f"- effect (required on invariant/family `changed`; `retire` only on `deleted`): "
        f"{json.dumps(list(v['effect_labels']))}\n"
        f"- invariant dispositions: {json.dumps(list(v['invariant_dispositions']))}\n"
        f"- family dispositions: {json.dumps(list(v['family_dispositions']))}\n"
        f"- onboarding dispositions: {json.dumps(list(v['onboarding_dispositions']))}\n"
        f"- membership dispositions: {json.dumps(list(v['membership_dispositions']))}\n"
        f"- record dispositions (DEC/INC/ASM/LIM/FLM/SCN/DGN/TRM/WKN/DPD): "
        f"{json.dumps(list(v['record_dispositions']))}\n"
        f"- planned dispositions: {json.dumps(list(v['planned_dispositions']))}\n"
        f"- reconsideration dispositions: {json.dumps(list(v['reconsider_dispositions']))}\n"
        f"- realization roles: {json.dumps(list(v['realization_roles']))}\n"
        f"- weakness kinds: {json.dumps(list(v['weakness_kinds']))}\n"
        f"- invariant admission criteria: {json.dumps(list(v['invariant_criteria']))}\n"
        f"- family admission criteria: {json.dumps(list(v['family_criteria']))}\n"
        f"- decision admission criteria: {json.dumps(list(v['decision_criteria']))}\n"
        f"- invariant keepable fields: {json.dumps(sorted(KEEPABLE_FIELDS['invariant']))}\n"
        f"- family keepable fields: {json.dumps(sorted(KEEPABLE_FIELDS['family']))}\n\n"
        "## 3. Covers, Entries, Records, and Dependents\n"
        f"- covers[] discriminator keys: {json.dumps(list(v['covers_keys']))}. Reference existing\n"
        '  sidecar entries as `{"id": "<ENT-id>"}` and newly authored handoff entries as\n'
        '  `{"handoff": "<entry-id>"}`. Never mix both keys in one cover object.\n'
        "- Existing invariant meaning unchanged (`moved` / `extended` / `no_impact`): DO NOT emit\n"
        "  a record update or overwrite `statement`/`title`/`scope` on attached entries; list\n"
        "  unchanged keepable fields in `keep`.\n"
        "- Existing invariant meaning changed (`changed`): requires BOTH a verbatim `diff_quote`\n"
        "  from the changed diff AND a verbatim `record_quote` from the stored invariant record,\n"
        "  an updated record in `records[]` (`kind: 'invariant'`, `id`, `keep`, `fields`), and a\n"
        "  `changed` history row with valid `effect` and all touched/stale `covers`.\n"
        "- `extended` (meaning unchanged + new realization/proof): requires BOTH verbatim quotes,\n"
        "  an entry in `entries[]` (`invariant_id: 'INV-...'`, `target`), and an `extended` row\n"
        '  with `covers` including `{"handoff": "<entry-id>"}` (no `effect`, no `records[]`).\n'
        "- Without BOTH exact verbatim quotes, you MUST choose `moved` (when anchors shifted),\n"
        "  `no_impact` (when zero anchors shifted), or `not_affected` (for same-file candidates).\n"
        "- New invariant admission: cite `spans_locations` ONLY with >=2 realized files; cite\n"
        "  `guarded_by_test` ONLY when a verified proof entry is emitted.\n"
        "- Family rows: `examined` is a list of bare stored invariant IDs (`INV-...` ONLY; NEVER\n"
        "  `handoff:<eid>`). When assigning a new invariant (`handoff:<eid>`) to a family, include\n"
        "  `handoff:<eid>` in that family's `records[].fields.members` and emit NO membership row.\n"
        "  When a new invariant joins no family, emit a `membership` row with `subject:\n"
        "  'handoff:<eid>'`, `disposition: 'no_family'`, `considered: ['FAM-...']`, and `reason`\n"
        "  ONLY (NO `covers`, `examined`, `effect`, `because`, `ref`, or `deferralIds`).\n"
        f"- Dependent (`DPD-...`) updates use `fields.stands_on_patch` with keys "
        f"{json.dumps(list(v['stands_on_patch_keys']))}, `fields.document`, and `fields.confirmed`\n"
        "  (`{task, role: 'curator', statement}`). Never emit both `stands_on` and\n"
        f"  `stands_on_patch`, and never emit writer-owned fields "
        f"{json.dumps(list(v['writer_owned_fields']))} inside `fields` or `stands_on_patch`.\n\n"
        "## 4. Onboarding Cards & Coherence\n"
        "- Existing cards >40 KB MUST use targeted `{find, replace}` hunks matching exact unique\n"
        "  verbatim substrings. Small/new cards may use `full_markdown` or `targeted_hunks`.\n"
        "- Never drop existing `[N]` markers unless removed from text and listed in `withdrawn_refs`.\n"
        "  Author NEW citations in blank-line-surrounded `| Finding | Anchor | Source |` tables\n"
        "  (omitting `[N]` so AR mints a new ref); re-cite EXISTING stale `[N]` in the same\n"
        "  3-column table keeping `[N]` at the end of the `Finding` cell.\n"
        "- Overview cards keep all citations at the end of the final `##` section (R80.7).\n"
        "- Coherence judgments cover every `(sourceFile, onboardingFile, classification)` 1:1 with\n"
        f"  `disposition` in {json.dumps(list(v['curator_dispositions']))} and a real `evidenceRef`\n"
        "  (`code:<rel-path>`, `memory:<rel-path>`, or `task:<rel-path>`).\n"
        "- Repair patches may fix schema/field/cover issues but may NEVER silently flip an already-\n"
        "  recorded history disposition; request fresh rejudgment instead.\n"
    )


def contract_sha256() -> str:
    """Stable SHA-256 digest of the canonical system contract."""
    return hashlib.sha256(build_system_contract().encode("utf-8")).hexdigest()


def _stage1_range_note(
    heading_range: Sequence[HeadingSection] | None, chunk_refs: Sequence[str] | None
) -> str:
    if not (heading_range or chunk_refs):
        return ""
    chunk_set = {str(r).strip() for r in (chunk_refs or ()) if str(r).strip()}
    spans = [
        {
            "heading": s.heading,
            "lines": [s.start_line, s.end_line],
            "markers": [m for m in s.marker_numbers if not chunk_set or m in chunk_set],
        }
        for s in (heading_range or ())
    ]
    chunk_line = (
        f"In this chunk, re-cite or withdraw ONLY stale ref(s) "
        f"{compact_json(list(chunk_refs))} (leave all other sections and remaining refs "
        "untouched for subsequent chunks).\n"
        if chunk_refs
        else "Leave all other sections untouched in this batch.\n"
    )
    sec_line = f"Emit targeted_hunks ONLY for sections: {compact_json(spans)}.\n" if spans else ""
    return (
        "\nOUTPUT SCOPE FOR THIS LARGE-CARD BATCH (full card is shown verbatim below):\n"
        f"{sec_line}{chunk_line}"
    )


def _cards_have_stale_anchors(cards: Sequence[Mapping[str, Any]]) -> bool:
    for card in cards:
        if card.get("stale_ref_nums"):
            return True
        for anchor in card.get("judgment_anchors") or ():
            if isinstance(anchor, Mapping) and str(anchor.get("state") or "").lower() != "current":
                return True
    return False


def build_stage1_cards_prompt(
    cards: Sequence[Mapping[str, Any]],
    *,
    heading_range: Sequence[HeadingSection] | None = None,
    chunk_refs: Sequence[str] | None = None,
    retry_error: str | None = None,
    strip_roots: Sequence[str] = (),
) -> str:
    """Build Stage 1 prompt for one or more cards (or one large card's heading range/chunk)."""
    expected_ids = [str(c.get("card_rel") or c.get("id") or "") for c in cards]
    range_note = _stage1_range_note(heading_range, chunk_refs)
    err_note = ""
    if retry_error:
        err_note = (
            "\nPREVIOUS ATTEMPT ERROR (fix exactly):\n"
            f"{sanitize_prompt_text(retry_error, strip_roots=strip_roots)}\n"
        )
    has_stale_anchors = _cards_have_stale_anchors(cards)
    stale_note = (
        "\nSTALE JUDGMENT REFERENCE ANCHORS (R198.1 — BLOCKING):\n"
        "For EVERY listed stale `[n]` in `stale_ref_nums` / `judgment_anchors`, do NOT return "
        '`action: "keep"`.\n'
        "Re-cite `[n]` by replacing its `- <finding> [n]` line with a blank-line-surrounded "
        "3-column citation table (`| Finding | Anchor | Source |` / `| --- | --- | --- |` / "
        "`| <accurate finding> [n] | `<symbol>` or n/a | <repo-path> |`) so Pass-2 "
        "`citation_fix` re-resolves its sidecar anchor — do NOT rewrite unchanged true prose "
        "unless code meaning changed; OR withdraw `[n]` by deleting `[n]` everywhere in the card "
        'and listing `"n"` in `withdrawn_refs`.\n'
        "NEVER repeat the same `[n]` on two 3-column table rows — keep ONE row for `[n]` (or "
        "omit `[n]` on any additional row so AR mints a new reference number).\n"
        if has_stale_anchors
        else ""
    )
    payload = sanitize_prompt_value(list(cards), strip_roots=strip_roots)
    return (
        "=== STAGE 1: ONBOARDING CARD REVIEW ===\n"
        "Return ONE JSON object with key `items`: EXACTLY one entry per listed `card_rel`.\n"
        "Each item schema:\n"
        '{"id": "<card_rel>", "action": "keep"|"update"|"create", "behavior_changed": bool, '
        '"summary": "<short>", "reason": "<short>", '
        '"targeted_hunks": [{"find": "<exact unique verbatim>", "replace": "<replacement>"}], '
        '"full_markdown": "<only if create or <=40KB update>", '
        '"withdrawn_refs": ["<N>"]}\n'
        "In any 3-column `| Finding | Anchor | Source |` table, `Source` MUST be bare "
        "repo-relative path(s) (e.g. `mcp/tests/foo.py` or `mcp/tests/foo.py:10-20`, "
        "semicolon-separated if multiple) — NEVER use scheme prefixes like `code:`, "
        "`memory:`, or `task:`.\n"
        f"{stale_note}"
        f"Expected card_rel IDs: {compact_json(expected_ids)}.\n"
        f"{range_note}{err_note}\n"
        f"--- CARDS ---\n{compact_json(payload)}\n"
    )


@dataclass(frozen=True, slots=True)
class StagePromptContext:
    """Shared deterministic context for Stage 2A/2B prompt builders."""

    leaf_id: str
    task_doc_ref: str
    strip_roots: Sequence[str] = ()
    verified_tests: Mapping[str, Sequence[str]] = field(default_factory=dict)
    invariant_briefs: Sequence[Mapping[str, Any]] = ()
    allow_developer_raise: bool = False


def _stage2a_unexplained_schema() -> str:
    criteria_list = "|".join(INVARIANT_CRITERIA)
    admission_shape = '{"criteria": ["<' + criteria_list + '>"], "justification": "<one sentence>"}'
    return (
        "For each covered unexplained hunk/file, decide `no_invariant`, `attach`, or `author`:\n"
        "  - `no_invariant` (DEFAULT): purely local implementation, import, docstring, "
        "refactor, test/allowlist bookkeeping, or wiring on files whose invariants already "
        "have shifted/existing realizations with no cross-cutting invariant "
        "(REQUIRED for deleteOnly hunks).\n"
        "  - `attach`: ONLY when the hunk introduces a genuinely new, distinct cross-location "
        "realization of an existing live invariant's statement not already anchored by an "
        "existing realization of that invariant (NEVER for single-line imports, docstrings, "
        "or helper plumbing). REQUIRES both verbatim `diff_quote` (>=6 chars from that "
        "hunk's diff) and verbatim `record_quote` (>=6 chars from the target invariant's "
        "statement or proofs); ungrounded `attach` is deterministically downgraded to "
        "`no_invariant`.\n"
        "  - `author`: ONLY for a genuinely new cross-cutting architectural invariant with "
        "no existing record (must satisfy admission criteria, `title` <=80 chars, `scope`, "
        "and proofs from `verified_tests`).\n"
        'Emit {"subject": "<row_subject>", "disposition": "no_invariant", "reason": "..."} '
        "in `history_rows` ONLY when `decision` is `no_invariant`.\n"
        "On `decision == 'author'`: emit ONLY `entries[]` (OMIT `invariant_id` — the writer "
        "mints it; emit NO `records[]` item and NO `hunk:*` history row).\n"
        "On `decision == 'attach'`: emit `entries[]` carrying the existing stored "
        "`invariant_id` (and NO `hunk:*` history row).\n"
        f"{ENTRY_KEEP_NOTE}"
        "A new authored invariant entry also requires `title` (<=80 chars), "
        '`scope: {"applicability": "...", "conditions": [...], "exclusions": [...]}`, '
        f"and `admission: {admission_shape}` "
        "(NEVER emit bare-string proofs or a separate `entries[]` item lacking `statement`).\n"
        'Item schema: {"id": "<row_subject>", "decision": "no_invariant"|"attach"|"author", '
        '"diff_quote": "<verbatim or empty>", "record_quote": "<verbatim or empty>", '
        '"reason": "<concise>", "entries": [...], "records": [...], "history_rows": [...]}\n'
    )


def _stage2a_schema(batch_kind: str) -> str:
    if batch_kind == "invariants":
        inv_disps = "|".join(LEAF_INVARIANT_DISPOSITIONS)
        return (
            "DEFAULT = `moved` when anchors shifted, `no_impact` when zero anchors shifted.\n"
            "`changed` and `extended` REQUIRE both verbatim `diff_quote` (>=6 chars from diff) "
            "and verbatim `record_quote` (>=6 chars from stored record).\n"
            f"{ENTRY_KEEP_NOTE}"
            f"{BECAUSE_FIELD_NOTE}"
            f'Item schema: {{"id": "<INV-id>", "disposition": "{inv_disps}", '
            '"diff_quote": "<verbatim or empty>", '
            '"record_quote": "<verbatim or empty>", "reasoning": "<concise>", '
            '"entries": [...], "records": [...], "history_row": {...}}\n'
        )
    if batch_kind == "same_file":
        return (
            "DEFAULT = `not_affected`. Emit `changed` or `extended` ONLY with BOTH verbatim "
            "`diff_quote` AND verbatim `record_quote`.\n"
            f"{ENTRY_KEEP_NOTE}"
            f"{BECAUSE_FIELD_NOTE}"
            'Item schema: {"id": "<path>::<INV-id>", "invariant_id": "<INV-id>", "path": "<path>", '
            '"verdict": "not_affected"|"changed"|"extended", "diff_quote": "<verbatim or empty>", '
            '"record_quote": "<verbatim or empty>", "reasoning": "<concise>", '
            '"entries": [...], "records": [...], "history_row": {...}}\n'
        )
    return _stage2a_unexplained_schema()


def build_stage2a_knowledge_prompt(
    batch_kind: str,
    items: Sequence[Mapping[str, Any]],
    ctx: StagePromptContext,
) -> str:
    """Build Stage 2A prompt with static-first KV-cache ordering before per-batch items."""
    expected_ids = [str(item["id"]) for item in items]
    static_header = (
        f"=== STAGE 2A: KNOWLEDGE TRIAGE ({batch_kind}) ===\n"
        "Return ONE JSON object with key `items`: EXACTLY one object per listed id.\n"
    )
    schema = _stage2a_schema(batch_kind)
    shared_ctx: dict[str, Any] = {
        "verified_tests": {k: list(v) for k, v in sorted(ctx.verified_tests.items())},
    }
    if ctx.invariant_briefs:
        shared_ctx["candidate_invariants"] = list(ctx.invariant_briefs)
    clean_shared = sanitize_prompt_value(shared_ctx, strip_roots=ctx.strip_roots)
    clean_items = sanitize_prompt_value({"items": list(items)}, strip_roots=ctx.strip_roots)
    return (
        f"{static_header}{schema}"
        f"Leaf: {ctx.leaf_id} | Task doc: {ctx.task_doc_ref}\n"
        f"\n--- SHARED CONTEXT ---\n{compact_json(clean_shared)}\n"
        f"Expected IDs: {compact_json(expected_ids)}.\n"
        f"\n--- INPUTS ---\n{compact_json(clean_items)}\n"
    )


def _stage2b_dependents_schema() -> str:
    effects_vocab = "|".join(ADMITTED_EFFECT_LABELS)
    return (
        'Item schema: {"id": "<DPD-id>", "action": "confirm"|"skip_deferred_unedited"|'
        '"retire"|"redefer", "reasoning": "<concise>", '
        '"record": {"key": "<DPD-id>", "kind": "dependent", "id": "<DPD-id>", "fields": {...}}, '
        '"history_row": {"subject": "<DPD-id>", "disposition": "changed", '
        f'"effect": "<{effects_vocab}>", "reason": "..."}}\n'
        'RecordRow rules: `action: "confirm"` updates the dependent record (bumping its '
        "revision), so `history_row.disposition` MUST be `changed` with a model-chosen "
        f"`effect` in `{effects_vocab}` (NEVER `no_impact` when emitting a `record` update). "
        '`effect` MUST be `retire` on `action: "retire"` (`disposition: "retired"`), and '
        "MUST be omitted on `no_impact` (only when no record is edited) or deferral "
        'dispositions (`action: "redefer"`).\n'
        f"{BECAUSE_FIELD_NOTE}"
        "Use `skip_deferred_unedited` ONLY when `deferred` is `true` AND `document_edited` is "
        "`false` (and not blocking); otherwise emit `confirm` (or `retire`/`redefer`).\n"
        "Use `stands_on_patch` (never `stands_on` together with `stands_on_patch`), and "
        "always include `fields.confirmed` on `confirm`.\n"
        f"{STANDS_ON_LINK_SHAPES_NOTE}"
        "Inspect `existing_stands_on` before editing: NEVER `add` an entry already in "
        "`existing_stands_on`, and ONLY `remove` or `update.old` entries matching an exact "
        "descriptor in `existing_stands_on` (preserving `kind`, nested `anchor`, `id`, "
        "`heading`).\n"
    )


def _stage2b_misc_schema(ctx: StagePromptContext) -> str:
    reconsider_disps = "|".join(RECONSIDER_DISPOSITIONS)
    raise_note = (
        f"Reconsideration dispositions: `{reconsider_disps}` (developer raise is permitted)."
        if ctx.allow_developer_raise
        else f"Reconsideration dispositions: `{reconsider_disps}` "
        "(do NOT emit `raise` without developer approval; use `still_rejected`)."
    )
    ref_keys = "|".join(PLANNED_REF_KEYS)
    record_prefixes = "/".join(RECORD_ROW_PREFIXES)
    record_disps = "|".join(RECORD_DISPOSITIONS)
    planned_disps = "|".join(PLANNED_DISPOSITIONS)
    effects_vocab = "|".join(ADMITTED_EFFECT_LABELS)
    return (
        'Universal subject rule: ALWAYS set every `history_rows[].subject` to `item["subject"]` '
        'verbatim — NEVER invent a prefix (e.g. emit `"WKN-..."`, NEVER `"weakness:WKN-..."`).\n'
        f"For record items (`weakness_anchor`, `touched_record`; prefixes `{record_prefixes}`): "
        f'emit a RecordRow with `subject: "<item.subject>"` and `disposition` in `{record_disps}` '
        f"(`no_impact` omits `effect`; `changed` requires model-chosen `effect` in `{effects_vocab}`; "
        '`retired` requires `effect: "retire"`; deferral dispositions apply to `DPD-*` only and omit `effect`).\n'
        f"{BECAUSE_FIELD_NOTE}"
        f"{raise_note}\n"
        "For `reconsider:*` items, ALWAYS emit one non-empty `history_rows` entry "
        '`{"subject": "reconsider:DEC-...#N", "disposition": "still_rejected", '
        '"reason": "..."}` ONLY (NEVER empty `history_rows`; NO `ref`, NO `covers`).\n'
        f"For `planned:*` items, `disposition` in `{planned_disps}`; where `ref` is admitted, "
        f"`ref` MUST be a single-key object with one of ({ref_keys}), NEVER a bare string.\n"
        "For `link_target` items, remove or restate the broken link via `records[]` (no history row answers it).\n"
        'Item schema: {"id": "<item-id>", "reasoning": "<concise>", '
        '"entries": [...], "records": [...], "history_rows": [...]}\n'
    )


def _stage2b_schema(batch_kind: str, ctx: StagePromptContext) -> str:
    if batch_kind == "families":
        fam_disps = "|".join(LEAF_FAMILY_DISPOSITIONS)
        mem_disps = "|".join(MEMBERSHIP_DISPOSITIONS)
        fam_no_because = f" {FAMILY_NO_BECAUSE_NOTE}" if FAMILY_NO_BECAUSE_NOTE else ""
        return (
            f"For `FAM-*` items: `disposition` in `{fam_disps}`; `history_row` is REQUIRED "
            "(non-null), and `history_row.examined` MUST list EVERY stored `INV-*` member "
            "in `family.members` (stored `INV-*` IDs ONLY; NEVER omit stored members, "
            f"NEVER emit `handoff:*`).{fam_no_because}\n"
            f'For `handoff:<eid>` items: use `disposition: "assigned"` (add `handoff:<eid>` to '
            "target `FAM-*.fields.members` in `records[]` and set `history_row: null` — NO "
            f"membership history row) OR `disposition` in `{mem_disps}` with `history_row: "
            '{"subject": "handoff:<eid>", "disposition": "no_family", "considered": ["FAM-..."], '
            '"reason": "..."}` ONLY (NO `covers`, `examined`, `effect`, `because`, `ref`).\n'
            'Item schema: {"id": "<FAM-id or handoff:entry>", "disposition": "<see above>", '
            '"reasoning": "<concise>", "records": [...], "history_row": {...}|null}\n'
        )
    if batch_kind == "dependents":
        return _stage2b_dependents_schema()
    return _stage2b_misc_schema(ctx)


def build_stage2b_prompt(
    batch_kind: str,
    items: Sequence[Mapping[str, Any]],
    ctx: StagePromptContext,
) -> str:
    """Build Stage 2B prompt with static-first KV-cache ordering before per-batch items."""
    expected_ids = [str(item["id"]) for item in items]
    static_header = (
        f"=== STAGE 2B: {batch_kind.upper()} ===\n"
        "Return ONE JSON object with key `items`: EXACTLY one object per listed id.\n"
    )
    schema = _stage2b_schema(batch_kind, ctx)
    clean_items = sanitize_prompt_value(list(items), strip_roots=ctx.strip_roots)
    return (
        f"{static_header}{schema}"
        f"Leaf: {ctx.leaf_id} | Task doc: {ctx.task_doc_ref}\n"
        f"Expected IDs: {compact_json(expected_ids)}.\n"
        f"\n--- INPUTS ---\n{compact_json(clean_items)}\n"
    )


def build_stage3_repair_prompt(
    *,
    stage_label: str,
    round_num: int,
    payload: Mapping[str, Any],
    strip_roots: Sequence[str] = (),
) -> str:
    """Build sanitized Stage 3 repair patch prompt with static-first KV-cache ordering."""
    raw_context = payload.get("context")
    shared_context = sanitize_prompt_value(
        dict(raw_context) if isinstance(raw_context, Mapping) else {},
        strip_roots=strip_roots,
    )
    variable_raw: dict[str, Any] = {
        "round": round_num,
        "problems": list(payload.get("problems") or ()),
        "affected": dict(payload.get("affected") or {}),
    }
    for key, value in payload.items():
        if key not in ("context", "problems", "affected", "round"):
            variable_raw[key] = value
    variable_payload = sanitize_prompt_value(variable_raw, strip_roots=strip_roots)
    effects_vocab = "|".join(ADMITTED_EFFECT_LABELS)
    return (
        f"=== STAGE 3: {stage_label} ===\n"
        "Return ONE JSON repair patch object with optional list keys:\n"
        '{"upsert_entries": [...], "upsert_records": [...], "upsert_history": [...], '
        '"remove_entry_ids": [...], "remove_record_keys": [...], '
        '"remove_history_subjects": [...], '
        '"request_fresh_rejudgment_subjects": [{"subject": "...", "trigger": "..."}]}\n'
        "NEVER silently flip an existing history disposition; list subjects needing a new\n"
        "judgment under `request_fresh_rejudgment_subjects`.\n"
        "For `touched_record` findings (e.g. `DEC-*` whose revision advanced after `still_rejected` "
        "refresh, or `DPD-*` missing a record history row), close them ONLY via `upsert_history`: "
        '{"subject": "<ID>", "disposition": "changed", '
        f'"effect": "<{effects_vocab}>", "reason": "..."}} — '
        "NEVER emit `upsert_records` for `touched_record`, and NEVER place history keys "
        "(`disposition`, `effect`, `reason`, `covers`, `examined`) inside `upsert_records`.\n"
        "For `reached_family` findings (`does not examine ...`), close them ONLY via "
        "`upsert_history` copying every member ID from `facts.members` (or the committed "
        "family record's `members` in `affected.records`) into `examined` — NEVER re-emit "
        "`upsert_records` unless a finding names the family record itself, and NEVER emit "
        "stale pre-commit `handoff:*` handles.\n"
        "For `unexplained_hunk` (`hunk:*`) or `unexplained_file` (`file:*`) findings, "
        '`upsert_history` MUST use `disposition: "no_invariant"` (NEVER `"no_impact"`).\n\n'
        f"--- SHARED CONTEXT ---\n{compact_json(shared_context)}\n\n"
        f"Round: {round_num}\n\n"
        f"--- PROBLEMS & AFFECTED ---\n{compact_json(variable_payload)}\n"
    )


def build_stage3_coherence_prompt(
    candidates: Sequence[Mapping[str, Any]],
    *,
    changed_memory_files: Sequence[str],
    summaries: Mapping[str, Any],
    refusal: Mapping[str, Any] | None = None,
    strip_roots: Sequence[str] = (),
) -> str:
    """Build Stage 3 curator_coherence batch prompt (static shared context before candidates)."""
    shared = sanitize_prompt_value(
        {
            "changed_memory_files": list(changed_memory_files),
            "summaries": dict(summaries),
        },
        strip_roots=strip_roots,
    )
    variable = sanitize_prompt_value(
        {
            "candidates": list(candidates),
            **({"refusal": dict(refusal)} if refusal else {}),
        },
        strip_roots=strip_roots,
    )
    allowed = "|".join(CURATOR_DISPOSITIONS)
    return (
        "=== STAGE 3: CURATOR COHERENCE JUDGMENTS ===\n"
        'Return ONE JSON object: {"judgments": [{"sourceFile": "...", "onboardingFile": "...", '
        f'"classification": "...", "disposition": "{allowed}", '
        '"rationale": "<concise>", "evidenceRef": "code:<sourceFile> or '
        'memory:onboarding/<onboardingFile> (or memory:<path-from-memoryRoot>) or task:<path>"}]}\n'
        "Every candidate's `onboardingFile` lives under `onboarding/` in memory — cite it as "
        "`memory:onboarding/<onboardingFile>` (explicit namespace; NEVER omit `onboarding/`), or "
        "cite an existing `code:<sourceFile>` / `task:<path>` file.\n"
        "Cover EVERY `(sourceFile, onboardingFile, classification)` candidate exactly once.\n\n"
        f"--- SHARED CONTEXT ---\n{compact_json(shared)}\n\n"
        f"--- CANDIDATES ---\n{compact_json(variable)}\n"
    )


__all__ = [
    "BECAUSE_FIELD_NOTE",
    "CANONICAL_VOCABULARIES",
    "COVERS_DISCRIMINATOR_KEYS",
    "CURATOR_DISPOSITIONS",
    "DECISION_CRITERIA",
    "FAMILY_CRITERIA",
    "FAMILY_NO_BECAUSE_NOTE",
    "INVARIANT_CRITERIA",
    "LEAF_FAMILY_DISPOSITIONS",
    "LEAF_INVARIANT_DISPOSITIONS",
    "REALIZATION_ROLES",
    "REQUIREMENT_REFERENCE_FIELDS",
    "REQUIREMENT_REFERENCE_SHAPE",
    "STANDS_ON_LINK_SHAPES_NOTE",
    "STANDS_ON_PATCH_KEYS",
    "StagePromptContext",
    "build_stage1_cards_prompt",
    "build_stage2a_knowledge_prompt",
    "build_stage2b_prompt",
    "build_stage3_coherence_prompt",
    "build_stage3_repair_prompt",
    "build_system_contract",
    "compact_json",
    "contract_sha256",
    "refusal_with_got",
    "sanitize_prompt_text",
    "sanitize_prompt_value",
]
