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
    f"`history_row.because` is OPTIONAL (list of `DEC-*` or {_REQ_SHAPE}); put prose in `reason`.\n"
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
    'Entries need `"id"`, `"statement"` XOR `"keep":["statement"]`, '
    f'`"target":[{{"path":"<rel>","locator":<loc>,"rationale":"..."}}]` (`<loc>` in {_LOC_TXT}), `"proofs":[{{"test":"...","facet":"..."}}]`.\n'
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
        "base",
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
        "rationale",
        "reason",
        "record_quote",
        "records",
        "repair_reasons",
        "revise_notes",
        "section_edits",
        "sidecar_references",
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
        "- Stage 1 emits typed `CardDecision` JSON (`section_edits`, `add_citations`, `revise_notes`, `withdraw_refs`); forbid GFM citation tables, `[N]` markers, scheme prefixes, and `add_citations` on `overview.md`.\n"
        "- Coherence respects `ground_truth`; repair patches never silently flip dispositions.\n"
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
        '"section_edits":[{"heading":"## <Name>","operation":"replace"|"append"|"insert"|"delete","body":"..."}],'
        '"add_citations":[{"finding":"...","anchor":"...","source":"<bare repo path>","section":"## Evidence","reference_number":null|N}],'
        '"revise_notes":[{"ref":N,"note":"..."}],"withdraw_refs":[N]}]}.\n'
        "Forbid GFM citation tables, `[N]` markers, scheme prefixes (`code:`/`memory:`/`task:`/`file:`), or `add_citations` on `overview.md`.\n"
    )
    return f"{hdr}Expected cards: {compact_json(expected)}.\n{extra}\n--- CARDS ---\n{compact_json(pay)}\n"


@dataclass(frozen=True, slots=True)
class StagePromptContext:
    leaf_id: str
    task_doc_ref: str
    strip_roots: Sequence[str] = ()
    verified_tests: Mapping[str, Sequence[str]] = field(default_factory=dict)
    invariant_briefs: Sequence[Mapping[str, Any]] = ()
    allow_developer_raise: bool = False
    family_briefs: Sequence[Mapping[str, Any]] = ()


def build_stage2a_knowledge_prompt(
    batch_kind: str, items: Sequence[Mapping[str, Any]], ctx: StagePromptContext
) -> str:
    if batch_kind == "invariants":
        d = "|".join(LEAF_INVARIANT_DISPOSITIONS)
        schema = f'DEFAULT=`moved`/`no_impact`; `changed`/`extended` need quotes.\n{ENTRY_KEEP_NOTE}{BECAUSE_FIELD_NOTE}Item: {{"id":"<INV-id>","disposition":"{d}","diff_quote":"...","record_quote":"...","reasoning":"...","entries":[...],"records":[...],"history_row":{{...}}}}\n'
    elif batch_kind == "same_file":
        schema = f'DEFAULT=`not_affected`; `changed`/`extended` need quotes.\n{ENTRY_KEEP_NOTE}{BECAUSE_FIELD_NOTE}Item: {{"id":"<path>::<INV-id>","invariant_id":"<INV-id>","path":"<path>","verdict":"not_affected"|"changed"|"extended","diff_quote":"...","record_quote":"...","entries":[...],"records":[...],"history_row":{{...}}}}\n'
    else:
        cr = "|".join(INVARIANT_CRITERIA)
        schema = f'Decide `no_invariant` (DEFAULT), `attach` (quotes+`invariant_id`), or `author` (`title`<=80, `scope`, `admission:{{"criteria":["{cr}"],"justification":"..."}}`).\n{ENTRY_KEEP_NOTE}Item: {{"id":"<subject>","decision":"no_invariant"|"attach"|"author","diff_quote":"...","record_quote":"...","reason":"...","entries":[...],"records":[...],"history_rows":[...]}}\n'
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
        schema = f"`FAM-*`: `disposition` in `{fd}`, `examined` lists ALL stored `INV-*`. {FAMILY_NO_BECAUSE_NOTE}\n`handoff:*`: `assigned` (`FAM-*` record, `history_row:null`) OR `{md}`.\n"
        shared_fams, render_items = _lift_family_briefs(items, ctx)
        if shared_fams:
            sj = compact_json(
                sanitize_prompt_value(
                    {"candidate_families": shared_fams}, strip_roots=ctx.strip_roots
                )
            )
            sh_block = f"\n--- SHARED CONTEXT ---\n{sj}\n"
    elif batch_kind == "dependents":
        schema = f"Actions: `confirm` (`changed`+`effect` in `{effs}`), `skip_deferred_unedited`, `retire` (`retired`+`retire`), `redefer`.\n{BECAUSE_FIELD_NOTE}{STANDS_ON_LINK_SHAPES_NOTE}"
    else:
        rec_d = [
            d for d in _hist.RECONSIDER_DISPOSITIONS if ctx.allow_developer_raise or d != "raise"
        ]
        p1, p2 = "/".join(_hist.RECORD_ROW_PREFIXES), "|".join(_hist.RECORD_DISPOSITIONS)
        p3, p4, p5 = (
            "|".join(rec_d),
            "|".join(_hist.PLANNED_DISPOSITIONS),
            "|".join(PLANNED_REF_KEYS),
        )
        schema = f"Verbatim `subject` (`{p1}`->`{p2}`; `reconsider:*`->`{p3}`; `planned:*`->`{p4}`, keys `{p5}`).\n{BECAUSE_FIELD_NOTE}"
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
    return (
        f"=== STAGE 3: {stage_label} ===\n"
        'Return {"upsert_entries":[...],"upsert_records":[...],"upsert_history":[...],"remove_entry_ids":[...],"remove_record_keys":[...],"remove_history_subjects":[...],"request_fresh_rejudgment_subjects":[{"subject":"...","trigger":"..."}]}.\n'
        f"No silent flips; no history keys in records; `changed` needs `effect` in `{effs}`; `hunk:`/`file:` needs `no_invariant`.\n\n"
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
        f'Return {{"judgments":[{{"sourceFile":"...","onboardingFile":"...","classification":"...","disposition":"{disps}","rationale":"...","evidenceRef":"code:<path>|memory:onboarding/<file>|task:<path>"}}]}}.\n'
        f"Respect `ground_truth` (`prose_changed` forbids 'sidecar-only'; if source & card deleted, cite `fallback_evidence_ref`).\n\n--- SHARED CONTEXT ---\n{compact_json(sh)}\n\n--- CANDIDATES ---\n{compact_json(var)}\n"
    )
