"""Canonical JSON-pipeline system contract, closed AR vocabularies, and 4-stage prompt builders (0 regexes)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, get_args

from agents_remember.application.knowledge_writer import stands_on_patch as _sop
from agents_remember.application.knowledge_writer.handoff import WRITER_OWNED_FIELDS
from agents_remember.application.knowledge_writer.record_keep import KEEPABLE_FIELDS
from agents_remember.models.knowledge.effect import ADMITTED_EFFECT_LABELS
from agents_remember.models.knowledge_files import history as _hist
from agents_remember.models.knowledge_files import shapes as _shapes
from agents_remember.models.knowledge_files.history_consolidation import CONSOLIDATION_DISPOSITIONS
from agents_remember.models.knowledge_files.records import WEAKNESS_KINDS
from agents_remember.models.knowledge_files.sidecars import RealizationRole
from agents_remember.models.lifecycles.curator_coherence import CuratorDisposition

from .config import STRICT_HANDOFF_KEYS
from .stage1.renderer import HeadingSection

INVARIANT_CRITERIA: Final = tuple(get_args(_shapes.InvariantCriterion))
FAMILY_CRITERIA: Final = tuple(get_args(_shapes.FamilyCriterion))
DECISION_CRITERIA: Final = tuple(get_args(_shapes.DecisionCriterion))
REALIZATION_ROLES: Final = tuple(get_args(RealizationRole))
CURATOR_DISPOSITIONS: Final = tuple(get_args(CuratorDisposition))
PLANNED_REF_KEYS: Final = tuple(_hist.PlannedRef.model_fields)
REQUIREMENT_REFERENCE_FIELDS: Final = tuple(_shapes.RequirementReference.model_fields)
_REQ_SHAPE = "{" + ", ".join(f'"{k}": "..."' for k in REQUIREMENT_REFERENCE_FIELDS) + "}"
REQUIREMENT_REFERENCE_SHAPE: Final[str] = _REQ_SHAPE
BECAUSE_FIELD_NOTE: Final[str] = (
    "`history_row.because` is OPTIONAL — OMIT `because` unless citing an existing `DEC-*` ID or "
    f"{_REQ_SHAPE} (NEVER put task/leaf IDs or prose in `because`; put prose in `reason`).\n"
)
FAMILY_NO_BECAUSE_NOTE: Final[str] = (
    "OMIT `because` on `FAM-*` rows." if "because" not in _hist.FamilyRow.model_fields else ""
)
_SYM_KEY = next(k for k in _shapes.SymbolLocator.model_fields if k != "kind")
_LR_FLDS = {k: 1 for k in _shapes.LineRangeLocator.model_fields if k != "kind"}
SOURCE_LOCATOR_SHAPES: Final[tuple[dict[str, Any], ...]] = (
    {"kind": _shapes.SymbolLocator.model_fields["kind"].default, _SYM_KEY: "<symbol>"},
    {"kind": _shapes.LineRangeLocator.model_fields["kind"].default, **_LR_FLDS},
    {"kind": _shapes.WholeFileLocator.model_fields["kind"].default},
)
_LOC_TXT = " | ".join(
    json.dumps(s, sort_keys=True, separators=(",", ":")) for s in SOURCE_LOCATOR_SHAPES
)
_WRITER_CAPTURED: Final = frozenset({"blob", "content", "revision"})


def _shape(keys: frozenset[str], mapping: Mapping[str, Any]) -> str:
    kept = sorted(keys - _WRITER_CAPTURED - {"heading"}, key=lambda s: (s != "kind", s))
    return json.dumps({k: mapping[k] for k in kept if k in mapping}, separators=(",", ":"))


_ANC_KEYS = sorted(_sop.ANCHOR_INNER_KEYS - _WRITER_CAPTURED, key=lambda s: (s != "path", s))
_ANC_IN = {k: ("<repo-rel>" if k == "path" else "<locator>") for k in _ANC_KEYS}
_F_SH = _shape(_sop.FILE_TARGET_KEYS, {"kind": "file", "path": "<repo-rel>"})
_A_SH = _shape(_sop.ANCHOR_TARGET_KEYS, {"kind": "anchor", "anchor": _ANC_IN})
_R_SH = _shape(_sop.RECORD_TARGET_KEYS, {"kind": "record", "id": "<REC-ID>"})
STANDS_ON_LINK_SHAPES_NOTE: Final[str] = (
    f"Link descriptors in `stands_on_patch`: {_F_SH} | {_A_SH} | {_R_SH} (`locator` in {_LOC_TXT}).\n"
)
ENTRY_KEEP_NOTE: Final[str] = (
    'Entries need `"id"`, `"invariant_id":"<INV-id>"` when targeting an existing invariant, '
    '"statement" XOR `"keep":["statement"]` (new rules without `invariant_id` also require `"title"` '
    'and `"scope":{"applicability":"...","conditions":[...],"exclusions":[...]}`), '
    f'`"target":[{{"path":"<rel>","locator":<loc>,"rationale":"..."}}]` (`<loc>` in {_LOC_TXT}), '
    '`"proofs":[{"test":"<path>::<name>","facet":"..."}]` (every proof object MUST have key '
    '`"test"` set to an exact string nodeid from `verified_tests` — NEVER omit `"test"`, NEVER put '
    '`"path"`/`"symbol"` at the proof object top level, and NEVER write prose/commands; use '
    '`"proofs":[]` if no `verified_tests` nodeid proves the entry).\n'
)
LEAF_INVARIANT_DISPOSITIONS: Final = tuple(
    d for d in _hist.INVARIANT_DISPOSITIONS if d not in CONSOLIDATION_DISPOSITIONS
)
LEAF_FAMILY_DISPOSITIONS: Final = tuple(
    d for d in _hist.FAMILY_DISPOSITIONS if d not in CONSOLIDATION_DISPOSITIONS
)
COVERS_DISCRIMINATOR_KEYS: Final = ("id", "handoff")
STANDS_ON_PATCH_KEYS: Final = tuple(
    sorted(_sop.STANDS_ON_PATCH_KEYS, key=lambda k: (k != "keep_unchanged", k))
)
_V1 = {
    "effect_labels": tuple(ADMITTED_EFFECT_LABELS),
    "invariant_dispositions": tuple(_hist.INVARIANT_DISPOSITIONS),
}
_V2 = {
    "family_dispositions": tuple(_hist.FAMILY_DISPOSITIONS),
    "onboarding_dispositions": tuple(_hist.ONBOARDING_DISPOSITIONS),
}
_V3 = {
    "membership_dispositions": tuple(_hist.MEMBERSHIP_DISPOSITIONS),
    "record_dispositions": tuple(_hist.RECORD_DISPOSITIONS),
}
_V4 = {
    "planned_dispositions": tuple(_hist.PLANNED_DISPOSITIONS),
    "reconsider_dispositions": tuple(_hist.RECONSIDER_DISPOSITIONS),
}
_V5 = {
    "invariant_criteria": INVARIANT_CRITERIA,
    "family_criteria": FAMILY_CRITERIA,
    "decision_criteria": DECISION_CRITERIA,
}
_V6 = {
    "realization_roles": REALIZATION_ROLES,
    "weakness_kinds": tuple(WEAKNESS_KINDS),
    "curator_dispositions": CURATOR_DISPOSITIONS,
}
_V7 = {
    "writer_owned_fields": tuple(sorted(WRITER_OWNED_FIELDS)),
    "covers_keys": COVERS_DISCRIMINATOR_KEYS,
}
CANONICAL_VOCABULARIES: Final[dict[str, tuple[str, ...]]] = (
    _V1
    | _V2
    | _V3
    | _V4
    | _V5
    | _V6
    | _V7
    | {"stands_on_patch_keys": STANDS_ON_PATCH_KEYS, "handoff_keys": STRICT_HANDOFF_KEYS}
)
# Source evidence, diffs, model-authored draft structures, and retry errors are preserved
# verbatim without regexes; private runtime paths and volatile metadata fields are normalized.
_PRESERVED_CONTENT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "add_citations",
        "affected",
        "assessments",
        "attributions",
        "base",
        "basis",
        "body",
        "diff",
        "diffText",
        "diff_quote",
        "diffs",
        "draft",
        "entries",
        "existing",
        "existing_markdown",
        "finding",
        "history",
        "history_row",
        "history_rows",
        "judgment_anchors",
        "note",
        "previous_patch_errors",
        "previous_write_refusals",
        "proposal",
        "proposition",
        "rationale",
        "reason",
        "record_quote",
        "records",
        "repair_reasons",
        "revise_notes",
        "section_edits",
        "sidecar_references",
        "source_diff_excerpt",
        "source_diffs",
        "statement",
        "summary",
        "title",
    }
)
_VOLATILE_META_KEYS: Final[frozenset[str]] = frozenset(
    {
        "at",
        "createdAt",
        "digest",
        "finishedAt",
        "promptSha256",
        "sha",
        "sha256",
        "startedAt",
        "timestamp",
        "ts",
        "updatedAt",
    }
)
_HEX_CHARS: Final[frozenset[str]] = frozenset("0123456789abcdefABCDEF")


def _sort_verbatim(val: Any) -> Any:
    if isinstance(val, (list, tuple)):
        return [_sort_verbatim(x) for x in val]
    if isinstance(val, Mapping):
        return {
            str(k): _sort_verbatim(v) for k, v in sorted(val.items(), key=lambda kv: str(kv[0]))
        }
    return val


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sanitize_prompt_text(text: str, *, strip_roots: Sequence[str] = ()) -> str:
    cleaned = text
    for root in sorted({r.rstrip("/") for r in strip_roots if r}, key=len, reverse=True):
        cleaned = cleaned.replace(root, "<root>")
    return cleaned


def _norm_volatile_scalar(value: Any, *, strip_roots: Sequence[str]) -> Any:
    if not isinstance(value, str):
        return value
    s = value.strip()
    if len(s) == 64 and all(c in _HEX_CHARS for c in s):
        return "<sha>"
    if len(s) >= 19 and s[4:5] == "-" and s[7:8] == "-" and s[10:11] in ("T", " "):
        return "<ts>"
    return sanitize_prompt_text(value, strip_roots=strip_roots)


def sanitize_prompt_value(value: Any, *, strip_roots: Sequence[str] = ()) -> Any:
    """Field-aware prompt canonicalizer preserving source evidence while scrubbing private metadata."""
    if isinstance(value, str):
        return sanitize_prompt_text(value, strip_roots=strip_roots)
    if isinstance(value, (list, tuple)):
        return [sanitize_prompt_value(x, strip_roots=strip_roots) for x in value]
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in sorted(value.items(), key=lambda kv: str(kv[0])):
            sk = str(k)
            if sk in _PRESERVED_CONTENT_KEYS:
                out[sk] = _sort_verbatim(v)
            elif sk in _VOLATILE_META_KEYS:
                out[sk] = _norm_volatile_scalar(v, strip_roots=strip_roots)
            else:
                out[sk] = sanitize_prompt_value(v, strip_roots=strip_roots)
        return out
    return value


def build_system_contract() -> str:
    vocab = "\n".join(
        f"- {k.replace('_', ' ')}: {json.dumps(list(v))}" for k, v in CANONICAL_VOCABULARIES.items()
    )
    ik, fk = (
        json.dumps(sorted(KEEPABLE_FIELDS["invariant"])),
        json.dumps(sorted(KEEPABLE_FIELDS["family"])),
    )
    return (
        "You are an Agents Remember guided curation worker. Reply with ONE strict JSON object only.\n\n"
        f"## 1. Closed Vocabularies\n{vocab}\n- invariant keepable: {ik} | family keepable: {fk}\n\n"
        "## 2. Rules\n"
        '- covers[] uses {"id":"ENT-..."} or {"handoff":"<id>"}; never mix or cite foreign IDs.\n'
        "- `changed`/`extended` need verbatim `diff_quote`+`record_quote`; new `title`<=80 single-line; `FAM-*` `examined` lists stored `INV-*`.\n"
        "- Stage 1 emits typed `CardDecision` JSON (`section_edits`, `add_citations`, `revise_notes`, `withdraw_refs`); forbid GFM citation tables, `[N]` markers, scheme prefixes, and NEW `add_citations` on `overview.md` (re-authoring existing `required_stale_refs` with `reference_number: N` is allowed).\n"
        "- Coherence respects `ground_truth`; repair patches stay within authorized scope.\n"
    )


def contract_sha256() -> str:
    return hashlib.sha256(build_system_contract().encode("utf-8")).hexdigest()


def build_stage1_cards_prompt(
    cards: Sequence[Mapping[str, Any]],
    *,
    heading_range: Sequence[HeadingSection] | None = None,
    chunk_refs: Sequence[str] | None = None,
    retry_error: str | None = None,
    strip_roots: Sequence[str] = (),
) -> str:
    expected = [str(c.get("card") or c.get("card_rel") or c.get("id") or "") for c in cards]
    notes: list[str] = []
    if heading_range:
        spans = [
            {
                "heading": s.heading,
                "lines": [s.start_line, s.end_line],
                "markers": list(s.marker_numbers),
            }
            for s in heading_range
        ]
        notes.append(f"SCOPE: emit section_edits ONLY for {compact_json(spans)}.")
    if chunk_refs:
        notes.append(f"CHUNK: address ONLY stale ref(s) {compact_json(list(chunk_refs))}.")
    if retry_error:
        notes.append(
            f"PREVIOUS ERROR: {sanitize_prompt_text(retry_error, strip_roots=strip_roots)}"
        )
    pay = sanitize_prompt_value(list(cards), strip_roots=strip_roots)
    extra = "\n".join(notes) + "\n" if notes else ""
    hdr = (
        "=== STAGE 1: TYPED ONBOARDING CARD DECISIONS ===\n"
        'Return {"items":[{"id":"<onboarding/...md>","card":"<onboarding/...md>","action":"unchanged"|"update"|"create"|"delete","summary":"...","behavior_changed":bool,'
        '"title":null|"<optional H1 on create>","governing_overview":null|"<optional overview link on create>",'
        '"section_edits":[{"heading":"## <Name>","operation":"replace"|"append"|"insert"|"delete","body":"..."}],'
        '"add_citations":[{"finding":"...","anchor":"...","source":"<bare repo path>","section":"## Evidence","reference_number":null|N}],'
        '"revise_notes":[{"ref":N,"note":"..."}],"withdraw_refs":[N]}]}.\n'
        "Forbid GFM citation tables, bracketed `[N]` markers in EVERY field including `summary` "
        "(write `ref N` without square brackets), or scheme prefixes (`code:`/`memory:`/`task:`/`file:`). "
        "NEVER target `## Governing Overview` in `section_edits` (it is protected and auto-rendered on "
        "`action='create'`; use optional top-level `title`/`governing_overview` instead) and never "
        "embed `## ...` headings inside `section_edits.body` (emit separate `section_edits` entries). "
        "On `overview.md` cards, leave `add_citations=[]` unless re-authoring an existing integer listed "
        "in `required_stale_refs` (never invent a new `reference_number`).\n"
        "NEVER use `section_edits` `operation='replace'` or `'delete'` on a section containing existing "
        "`[N]` markers (unless every marker in that section is in `withdraw_refs`); omit cited sections "
        "from `section_edits` or use `operation='append'`.\n"
        "Address EVERY integer in `required_stale_refs` by re-authoring it via `add_citations` with "
        "`reference_number: N` (use bare repo `source` path `dir/file.ext` for whole-file or "
        "`dir/file.ext:start-end` for line ranges; `anchor` is a backticked symbol or `'n/a'`) or "
        "removing it via `withdraw_refs`; do NOT use `revise_notes` alone for `stale:content` refs.\n"
        "For EVERY integer in `required_note_revisions`, emit a `revise_notes` entry "
        '`{"ref": N, "note": "..."}` and do NOT re-author or withdraw ref `N` in `add_citations` '
        "or `withdraw_refs` (when both prose edits and `required_note_revisions` apply to the same "
        "card, emit `section_edits` and `revise_notes` together in one `action='update'` item). "
        "For EVERY new citation (and ALWAYS on `action='create'`), set `reference_number: null` "
        "(the renderer assigns numbers automatically); set `reference_number: N` ONLY to re-author "
        "an existing marker `N` already present on the card.\n"
        "Obey each card's `allowed_actions` strictly. When `exists=false`, NEVER emit "
        "`action='delete'` or `action='update'`; emit `action='create'` ONLY when `'create'` "
        "is in `allowed_actions` (absent card and sidecar for a live source file or overview), "
        "and emit `action='unchanged'` when `'unchanged'` is the only allowed action (for "
        "example, a deleted/missing source file or an orphan sidecar).\n"
    )
    return f"{hdr}\n--- CARDS ---\n{compact_json(pay)}\nExpected cards: {compact_json(expected)}.\n{extra}"


@dataclass(frozen=True, slots=True)
class StagePromptContext:
    leaf_id: str
    task_doc_ref: str
    strip_roots: Sequence[str] = ()
    verified_tests: Mapping[str, Sequence[str]] = field(default_factory=dict)
    invariant_briefs: Sequence[Mapping[str, Any]] = ()
    family_briefs: Sequence[Mapping[str, Any]] = ()


def build_stage2a_knowledge_prompt(
    batch_kind: str, items: Sequence[Mapping[str, Any]], ctx: StagePromptContext
) -> str:
    if batch_kind == "invariants":
        d = "|".join(LEAF_INVARIANT_DISPOSITIONS)
        schema = (
            "DEFAULT=`moved`/`no_impact`; `changed`/`extended` need quotes. "
            'ALWAYS include `{"id":"<ENT-id>"}` in `history_row.covers` for EVERY ID in `required_cover_ids` '
            '(touched/stale existing anchors; use `{"id":"<id>"}` ONLY for stored IDs in `owned_entry_ids` '
            'and `{"handoff":"<handle>"}` ONLY for local draft handles in `existing_handoff_handles` or '
            "this reply's `entries[]`; do NOT duplicate existing realizations in `entries[].target` — "
            "re-anchor them via `covers` and only put genuinely NEW targets/proofs in `entries`). "
            "`extended` keeps the stored invariant statement/scope/revision UNCHANGED and REQUIRES at "
            "least one added `entries[]` item (unless an existing handoff entry for this subject is already retained in the draft) "
            '(with `"id"`, `"invariant_id"`, `"keep":["statement"]`, '
            'and `"target"` or `"proofs"`, OMIT `"statement"`/`"scope"` and set `records:[]`); if not '
            "adding or retaining a realization/proof use `moved`/`no_impact` (or `changed`+`effect`). "
            'To modify stored invariant fields (`statement`/`scope`/`title`) use `disposition:"changed"` '
            'with `history_row.effect` AND `records:[{"id":"<INV-id>","key":"<INV-id>","kind":"invariant","fields":{...},"keep":["<unchanged field>",...]}]` '
            '(NEVER put `"invariant_id"`, `"disposition"`, `"effect"`, or `"reason"` in `records[]`; put `"keep"` beside `"fields"` without overlapping `"fields"` and cover all 3 scope fields `applicability`/`conditions`/`exclusions` across `fields`+`keep`). '
            'Emit `entries[]` ONLY for new targets/proofs (every `entries[]` item targeting an existing invariant MUST include `"id"` and `"invariant_id":"<INV-id>"`).\n'
            f"{ENTRY_KEEP_NOTE}{BECAUSE_FIELD_NOTE}"
            f'Item: {{"id":"<INV-id>","disposition":"{d}","diff_quote":"...","record_quote":"...","reasoning":"...","entries":[...],"records":[...],'
            '"history_row":{"subject":"<INV-id>","disposition":"<same>","effect":"<if changed>","covers":[{"id":"<required_cover_id>"}],"reason":"<non-empty reason>"}}\n'
        )
    elif batch_kind == "same_file":
        schema = (
            "STRONG DEFAULT=`not_affected` (`entries:[],records:[],history_row:null`) unless the diff directly changes or extends a listed invariant's obligations (with verbatim `diff_quote`+`record_quote`). "
            '`extended` REQUIRES a new `entries[]` item (with `"id"`, `"invariant_id"`, `"keep":["statement"]`, and `"target"`/`"proofs"`, OMIT `"statement"`/`"scope"`, `records:[]`); '
            'if not adding a new realization/proof use `not_affected` (or `verdict:"changed"` + `history_row.effect` + '
            '`records:[{"id":"<INV-id>","key":"<INV-id>","kind":"invariant","fields":{...},"keep":["<unchanged field>",...]}]` '
            '(NEVER put `"invariant_id"` or history keys in `records[]`; put `"keep"` beside `"fields"` covering all 3 scope fields across `fields`+`keep`). '
            'Emit `entries[]` ONLY for new targets/proofs (every `entries[]` item MUST include `"id"` and `"invariant_id":"<INV-id>"`).\n'
            f"{ENTRY_KEEP_NOTE}{BECAUSE_FIELD_NOTE}"
            'Item: {"id":"<path>::<INV-id>","invariant_id":"<INV-id>","path":"<path>","verdict":"not_affected"|"changed"|"extended","diff_quote":"...","record_quote":"...","entries":[...],"records":[...],'
            '"history_row":null|{"subject":"<INV-id>","disposition":"changed"|"extended","effect":"<if changed>","reason":"<non-empty reason>"}}\n'
        )
    else:
        cr = "|".join(INVARIANT_CRITERIA)
        schema = (
            "Decide `no_invariant` (DEFAULT) for local helpers/plumbing/wiring/tests/refactoring hunks (`entries:[],records:[],history_rows:[]`, concise `reason`), "
            '`attach` ONLY when a hunk directly realizes an existing `INV-*` in `candidate_invariants` with verbatim `diff_quote`+`record_quote`: EVERY `entries[]` item MUST carry a unique local handle `"id"` (e.g. `"e1"`, `"e2"`, ... — never repeat an `"id"` within `entries[]`), `"invariant_id":"INV-..."`, `"keep":["statement"]`, and `"target":[...]` (leave `records:[]`, omit hunk from `history_rows`), or '
            f'`author` ONLY for a genuinely new cross-module/guarded rule: `records:[]`, `history_rows:[]`, and EVERY `entries[]` item MUST carry a unique local handle `"id"` (e.g. `"e1"`, `"e2"`, ... — unique per entry in `entries[]`), `"title"`<=80, `"statement"`, `"scope":{{"applicability":"...","conditions":[...],"exclusions":[...]}}`, `"admission":{{"criteria":["{cr}"],"justification":"..."}}` (include `"guarded_by_test"` ONLY when `proofs[]` is non-empty!), and `"target":[...]` (NO `"invariant_id"`).\n'
            f'{ENTRY_KEEP_NOTE}Item: {{"id":"<subject>","decision":"no_invariant"|"attach"|"author","diff_quote":"...","record_quote":"...","reason":"...","entries":[...],"records":[...],"history_rows":[...]}}\n'
        )
    sh: dict[str, Any] = {
        "verified_tests": {k: list(v) for k, v in sorted(ctx.verified_tests.items())}
    }
    if ctx.invariant_briefs:
        sh["candidate_invariants"] = list(ctx.invariant_briefs)
    sj = compact_json(sanitize_prompt_value(sh, strip_roots=ctx.strip_roots))
    ij = compact_json(sanitize_prompt_value({"items": list(items)}, strip_roots=ctx.strip_roots))
    eids = compact_json([str(it["id"]) for it in items])
    return f"=== STAGE 2A: KNOWLEDGE TRIAGE ({batch_kind}) ===\nReturn ONE JSON object with key `items`: one per id.\n{schema}Leaf: {ctx.leaf_id} | Task: {ctx.task_doc_ref}\n\n--- SHARED CONTEXT ---\n{sj}\nExpected IDs: {eids}.\n\n--- INPUTS ---\n{ij}\n"


def _lift_family_briefs(
    items: Sequence[Mapping[str, Any]], ctx: StagePromptContext
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    shared_fams = [dict(f) for f in ctx.family_briefs]
    slim_items: list[dict[str, Any]] = []
    for it in items:
        row = dict(it)
        if isinstance(cf := row.pop("candidate_families", None), Sequence) and not shared_fams:
            shared_fams = [dict(f) for f in cf if isinstance(f, Mapping)]
        slim_items.append(row)
    return shared_fams, slim_items


def build_stage2b_prompt(
    batch_kind: str, items: Sequence[Mapping[str, Any]], ctx: StagePromptContext
) -> str:
    effs = "|".join(ADMITTED_EFFECT_LABELS)
    sh_block = ""
    render_items: Sequence[Mapping[str, Any]] = items
    if batch_kind == "families":
        fd, md = "|".join(LEAF_FAMILY_DISPOSITIONS), "|".join(_hist.MEMBERSHIP_DISPOSITIONS)
        schema = (
            f"`FAM-*`: `disposition` in `{fd}` (DEFAULT `no_impact` MUST leave `records:[]`!), "
            "`history_row.examined` MUST list EVERY stored `INV-*` from `required_members` "
            "(EXCEPT when replacing `fields.members` in `records[]`, where `examined` MUST equal "
            "the exact union of `base_members` and the replacement `fields.members`, omitting any "
            f"transient dirty members removed by the replacement). {FAMILY_NO_BECAUSE_NOTE}\n"
            f'`disposition:"changed"` on `FAM-*` REQUIRES BOTH a matching `FAM-*` record in `records[]` updating the changed family fields (e.g. `guarantee`, `members`, `routes`) AND `history_row.effect` in `{effs}` '
            '(EXCEPT when `prior_leaf_changed_row` is present and the family record/members did not change again: NEVER downgrade a `FAM-*` with `prior_leaf_changed_row` to `no_impact`/`assigned`/`rerouted`; emit `disposition:"changed"` carrying its original `effect` and full `required_members` in `examined` with `records:[]`, or include an updated `FAM-*` record in `records[]` if the family changed again, or `retired` if retiring); '
            "emit `records` ONLY on `FAM-*` `changed` or `handoff:*` `assigned`: "
            '`{"id":"<FAM-id>","key":"<FAM-id>","kind":"family","fields":{...},"keep":["<unchanged field>",...]}` '
            "(`fields` MUST be a JSON object, NEVER null/omitted; put `keep` beside `fields` without overlapping).\n"
            f"`handoff:*`: `assigned` (`FAM-*` record, `history_row:null`) OR `{md}` (matching `history_row`, no `covers`).\n"
            f'Item: {{"id":"<FAM-id|handoff:...>","disposition":"{fd}|assigned|{md}",'
            '"records":[...],"history_row":null|{"subject":"<id>","disposition":"...","effect":"<if changed>","examined":["INV-..."],"reason":"..."}}\n'
        )
        shared_fams, render_items = _lift_family_briefs(items, ctx)
        if shared_fams:
            sj = compact_json(
                sanitize_prompt_value(
                    {"candidate_families": shared_fams}, strip_roots=ctx.strip_roots
                )
            )
            sh_block = f"\n--- SHARED CONTEXT ---\n{sj}\n"
    elif batch_kind == "dependents":
        schema = (
            "EVERY action except `skip_deferred_unedited` REQUIRES a non-null singular `history_row` JSON object "
            '(NEVER `"history_row":null`, NEVER plural `"history_rows"`). '
            "When `document_deleted=true` (`document_state='deleted'`): ONLY `action:'retire'` is valid "
            '(NEVER `confirm`, `redefer`, or `skip_deferred_unedited`, even when `deferred=true`); set `"record":null` '
            "(the pipeline deterministically constructs canonical `remove:true, fields:{}` with zero `confirmed` injection) "
            "AND `history_row` with `disposition:'retired'` + `effect:'retire'`. "
            "When `document_deleted=false` (`live`/`edited`/`renamed`/`unknown`): NEVER use `action:'retire'`, "
            "NEVER inject a `'remove'` key in `record`, and NEVER emit a `'retired'` row. "
            f"Actions: `confirm` (when `document_deleted=false`; for stale non-deferred `stalenessState='stale'` or `document_edited=true`/`renamed`/`unknown`, "
            f"you MUST include BOTH `record` with `confirmed.statement` + `stands_on_patch` AND `history_row` with disposition `changed` + `effect` in `{effs}`), "
            '`skip_deferred_unedited` (ONLY when `document_state=\'live\'`, `deferred=true`, `has_blocking_deferral=false`, and `document_edited=false`; set `"record":null,"history_row":null`), '
            '`retire` (ONLY when `document_deleted=true`; set `"record":null` + `history_row` with disposition `retired` + `effect` `retire`), '
            "`redefer` (ONLY when `document_state='live'` & `document_edited=false`; deferral-only `record.fields` with `defer`/`redefer`/`lift` — NEVER include confirmation keys `confirmed`/`document`/`stands_on`/`stands_on_patch`/`resolveDeferrals`; "
            "when `has_blocking_deferral=true`, you MUST resolve every ID in `blocking_deferral_ids` via `action:'redefer'` with `record.fields.redefer` (`disposition:'re_deferred'`) or `record.fields.lift` (`disposition:'deferral_lifted'`), NEVER `skip_deferred_unedited` or unedited `confirm`; "
            "when `document_edited=true`, you MUST use `confirm` with `record` + `disposition:'changed'` + `effect` — NEVER `redefer` or `skip_deferred_unedited`).\n"
            f"{BECAUSE_FIELD_NOTE}{STANDS_ON_LINK_SHAPES_NOTE}"
            'Item: {"id":"<DPD-id>","action":"confirm"|"skip_deferred_unedited"|"retire"|"redefer",'
            '"record":null|{"id":"<DPD-id>","key":"<DPD-id>","kind":"dependent","fields":{"document":"<doc>","confirmed":{"statement":"..."},"stands_on_patch":{"keep_unchanged":true}}},'
            '"history_row":null|{"subject":"<DPD-id>","disposition":"changed"|"no_impact"|"retired"|"deferred"|"re_deferred"|"deferral_lifted","effect":"<eff if changed|retired>","reason":"..."}}\n'
        )
    else:
        p1, p2 = "/".join(_hist.RECORD_ROW_PREFIXES), "|".join(_hist.RECORD_DISPOSITIONS)
        p3 = "|".join(_hist.RECONSIDER_DISPOSITIONS)
        p4, p5 = "|".join(_hist.PLANNED_DISPOSITIONS), "|".join(PLANNED_REF_KEYS)
        schema = (
            f"Verbatim `subject` (`{p1}`->`{p2}`; `reconsider:*`->`{p3}`, "
            "default `still_rejected` and use `raise` only when the reconsider condition genuinely "
            f"needs developer escalation; `planned:*`->`{p4}`, keys `{p5}`).\n{BECAUSE_FIELD_NOTE}"
            'Item: {"id":"<subject>","records":[...],"history_rows":[{"subject":"<subject>","disposition":"...","effect":"<eff if changed>","reason":"..."}]}\n'
        )
    ij = compact_json(sanitize_prompt_value(list(render_items), strip_roots=ctx.strip_roots))
    eids = compact_json([str(it["id"]) for it in items])
    return f"=== STAGE 2B: {batch_kind.upper()} ===\nReturn ONE JSON object with key `items`: one per id.\n{schema}Leaf: {ctx.leaf_id} | Task: {ctx.task_doc_ref}{sh_block}\nExpected IDs: {eids}.\n\n--- INPUTS ---\n{ij}\n"


def build_stage3_repair_prompt(
    *, stage_label: str, round_num: int, payload: Mapping[str, Any], strip_roots: Sequence[str] = ()
) -> str:
    rc = payload.get("context")
    sh = sanitize_prompt_value(dict(rc) if isinstance(rc, Mapping) else {}, strip_roots=strip_roots)
    ex = {k: v for k, v in payload.items() if k not in ("context", "problems", "affected", "round")}
    raw_v: dict[str, Any] = {"round": round_num, "problems": list(payload.get("problems") or ())}
    raw_v |= {"affected": dict(payload.get("affected") or {}), **ex}
    var = sanitize_prompt_value(raw_v, strip_roots=strip_roots)
    effs = "|".join(ADMITTED_EFFECT_LABELS)
    rec_shape = (
        'Record item: `{"id":"<INV|FAM|DPD|DEC|WKN|ASM-id>","key":"<same id>","kind":"invariant|family|dependent|decision|weakness|assumption","fields":{...}}` '
        "(add `\"keep\":[\"<unchanged field>\",...]` beside `fields` ONLY on `kind:'invariant'` and `kind:'family'` updates — NEVER on `dependent`/`decision`/`weakness`/`assumption`; "
        "NO `patch`, NO history keys like `covers`/`disposition` on records or inside `fields`; `keep` never overlaps `fields` and ONLY lists fields actually stored on the record; "
        "for `kind:'invariant'` updates, ALL 3 scope fields `applicability`/`conditions`/`exclusions` MUST appear in `fields` or `keep`).\n"
    )
    hist_shape = (
        'History item: `{"subject":"<id|onboarding:...|hunk:...>","disposition":"...","effect":"<if changed>","reason":"<non-empty>"}` '
        "(keep `upsert_entries:[]` for record-field updates; every entry in `upsert_entries` MUST carry `'id'`, include `'invariant_id'` ONLY when targeting an existing stored invariant, and OMIT `'invariant_id'` when repairing a newly authored entry which carries `title`/`statement`/`scope`/`admission`; "
        "NOTE: 'an extended invariant row covers an added entry' means an `extended` row MUST have a new entry in `upsert_entries` + `covers:[{'handoff':'<id>'}]` (unless an existing handoff entry for this subject is already retained in the draft) — NEVER drop `covers` or add `fields.covers`! If no new or retained entry belongs, request fresh rejudgment via `request_fresh_rejudgment_subjects`; "
        "for `update_history` targeting `ROW-*`, look up its exact `subject` and `disposition` in `affected.history` or `row_id_to_subject` and emit THAT `subject` — NEVER `subject:'ROW-...'`; "
        'for `FAM-*` history rows, include `"examined":["INV-...",...]` listing every stored/required member from `context.stored_families`, `affected.records`, or `problems[].facts.members` (leave `upsert_records:[]` on `no_impact` or when restating `context.prior_leaf_changed_rows` with its original `effect` without changing the family record again); '
        f"for `update_record` on an invariant, emit BOTH `upsert_records[]` AND a matching `upsert_history[]` row with `disposition:'changed'` and `effect` in `{effs}`).\n"
    )
    return (
        f"=== STAGE 3: {stage_label} ===\n"
        'Return {"upsert_entries":[...],"upsert_records":[...],"upsert_history":[...],"remove_entry_ids":[...],"remove_record_keys":[...],"remove_history_subjects":[...],"request_fresh_rejudgment_subjects":[{"subject":"...","trigger":"..."}]}.\n'
        f"Stay within authorized scope; no history keys in records; `changed` needs `effect` in `{effs}`; `hunk:`/`file:` needs `no_invariant`.\n"
        f"{rec_shape}{hist_shape}{BECAUSE_FIELD_NOTE}\n"
        f"--- SHARED CONTEXT ---\n{compact_json(sh)}\n\nRound: {round_num}\n\n--- PROBLEMS & AFFECTED ---\n{compact_json(var)}\n"
    )


def build_stage3_coherence_prompt(
    candidates: Sequence[Mapping[str, Any]],
    *,
    changed_memory_files: Sequence[str],
    summaries: Mapping[str, Any],
    refusal: Mapping[str, Any] | None = None,
    strip_roots: Sequence[str] = (),
) -> str:
    sh_in = {"changed_memory_files": list(changed_memory_files), "summaries": dict(summaries)}
    sh = sanitize_prompt_value(sh_in, strip_roots=strip_roots)
    var_in: dict[str, Any] = {"candidates": list(candidates)}
    if refusal:
        var_in["refusal"] = dict(refusal)
    var = sanitize_prompt_value(var_in, strip_roots=strip_roots)
    disps = "|".join(CURATOR_DISPOSITIONS)
    return (
        "=== STAGE 3: CURATOR COHERENCE JUDGMENTS ===\n"
        f'Return {{"judgments":[{{"sourceFile":"...","onboardingFile":"...","classification":"...","disposition":"{disps}","rationale":"...","evidenceRef":"code:<file>|memory:onboarding/<onboardingFile>|task:<path>"}}]}}.\n'
        "Copy `sourceFile`, `onboardingFile` (WITHOUT extra `onboarding/` prefix), and `classification` verbatim from each candidate. "
        "`evidenceRef` MUST name an existing file: use `memory:onboarding/<onboardingFile>` for `route-overview`, `entity-row`, or any candidate with `source_exists=false` & `card_md_exists=true` (never `code:<dir>` or `code:entity:...`), "
        "`code:<sourceFile>` only when `source_exists=true` and `sourceFile` is a file, or `ground_truth.fallback_evidence_ref` when source & card were deleted. "
        "Respect `ground_truth` (`classification='file-sidecar'` is only the category name) and ground `rationale` strictly in `ground_truth` (`changed_route_sources`, `changed_backing_sources`, `source_diff_excerpt`): cite ONLY files, symbols, and edits explicitly present in `ground_truth`, never assume files absent from `changed_route_sources`, and when `source_diff_excerpt` notes omitted lines summarize only the shown changes rather than guessing omitted lines. "
        "For `entity-row` candidates, read `entity_backing_sources`, `existing_backing_sources`, `changed_backing_sources`, `missing_backing_sources`, and `entity_row_present`; NEVER describe a live entity with `existing_backing_sources` as deleted or retired. "
        "Distinguish card deletion (`card_action='deleted'` / `card_deleted=true`) from rewritten prose (`prose_changed=true` & `card_md_exists=true`): when `card_deleted=true` and `source_exists=false`, state that the source file and card were deleted; if `fallback_evidence_changed=false`, the fallback overview/file was NOT modified (it is only a resolvable existing evidence anchor — NEVER claim the deleted card's content was absorbed or merged into an untouched overview). "
        "When `prose_changed=true` and `card_md_exists=true` describe the updated `.md` card prose directly and DO NOT write 'sidecar-only'/'only sidecar'/'prose unchanged'/'markdown unchanged' anywhere in `rationale`; when `card_md_exists=true` DO NOT write 'card deleted'.\n\n"
        f"--- SHARED CONTEXT ---\n{compact_json(sh)}\n\n--- CANDIDATES ---\n{compact_json(var)}\n"
    )
