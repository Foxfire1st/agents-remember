"""Handoff draft, provenance ledger, entry-ID namespacing, guarded repair patches, and strict write."""

from __future__ import annotations

import copy
import json
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents_remember.application.knowledge_writer.record_keep import KEEPABLE_FIELDS
from agents_remember.application.knowledge_writer.row_tests import TEST_KEYS
from agents_remember.models.knowledge_files.history import RECORD_ROW_PREFIXES

from .config import STRICT_HANDOFF_KEYS, HarnessAbort, StopReason

_CALL_PREFIX_RE = re.compile(r"^(call-\d+)")
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")
_BARE_ID_LIST_KEYS = frozenset({"members", "examined", "considered"})
_LIST_PATCH_SECTIONS = (
    "upsert_entries",
    "upsert_records",
    "upsert_history",
    "remove_entry_ids",
    "remove_record_keys",
    "remove_history_subjects",
    "request_fresh_rejudgment_subjects",
)


@dataclass
class HandoffDraft:
    """Mutable working handoff with strictly ``entries``, ``records``, and ``history``."""

    entries: list[dict[str, Any]] = field(default_factory=list)
    records: list[dict[str, Any]] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)

    def to_strict_dict(self) -> dict[str, Any]:
        raw = {
            "entries": copy.deepcopy(self.entries),
            "records": copy.deepcopy(self.records),
            "history": copy.deepcopy(self.history),
        }
        assert tuple(raw.keys()) == STRICT_HANDOFF_KEYS
        return raw

    def upsert_entry(self, entry: dict[str, Any]) -> None:
        _upsert_by_keys(self.entries, entry, ("id",))

    def remove_entry(self, entry_id: str) -> None:
        self.entries = _remove_by_keys(self.entries, entry_id, ("id",))

    def upsert_record(self, record: dict[str, Any]) -> None:
        _upsert_by_keys(self.records, record, ("key", "id"))

    def remove_record(self, key_or_id: str) -> None:
        self.records = _remove_by_keys(self.records, key_or_id, ("key", "id"))

    def upsert_history(
        self,
        row: dict[str, Any],
        *,
        allow_disposition_change: bool = False,
        merge_same_pass: bool = False,
    ) -> None:
        subject = str(row.get("subject") or "").strip()
        new_disp = str(row.get("disposition") or "").strip().lower()
        if subject:
            for idx, existing in enumerate(self.history):
                if str(existing.get("subject") or "").strip() != subject:
                    continue
                old_disp = str(existing.get("disposition") or "").strip().lower()
                if merge_same_pass:
                    self.history[idx] = merge_history_rows(existing, row)
                    return
                if not allow_disposition_change and old_disp and new_disp and old_disp != new_disp:
                    raise HarnessAbort(
                        StopReason.REPAIR_EXHAUSTED,
                        f"unauthorized history disposition flip blocked for {subject!r}: "
                        f"{old_disp} -> {new_disp}",
                    )
                break
        _upsert_by_keys(self.history, row, ("subject",))

    def remove_history(self, subject: str) -> None:
        self.history = _remove_by_keys(self.history, subject, ("subject",))


_VERDICT_STRENGTH: dict[str, int] = {
    "no_impact": 0,
    "moved": 1,
    "extended": 2,
    "changed": 3,
    "deleted": 4,
}


def verdict_strength(disposition: str) -> int:
    """Rank invariant dispositions so within-pass merges deterministically pick the strongest."""
    return _VERDICT_STRENGTH.get(disposition.strip().lower(), -1)


def _union_list_items(first: Any, second: Any) -> list[Any]:
    out: list[Any] = []
    seen: set[str] = set()
    for src in (first, second):
        for item in src if isinstance(src, list) else ():
            key = json.dumps(item, sort_keys=True, ensure_ascii=False)
            if key not in seen:
                seen.add(key)
                out.append(copy.deepcopy(item))
    return out


def _merge_reasons(first: Any, second: Any) -> str:
    r1 = str(first or "").strip()
    r2 = str(second or "").strip()
    if r1 and r2 and r1 != r2 and r2 not in r1 and r1 not in r2:
        return f"{r1}; {r2}"
    return r1 or r2


def merge_history_rows(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Deterministically merge two within-pass rows for the same subject to the strongest verdict."""
    old_disp = str(existing.get("disposition") or "").strip().lower()
    new_disp = str(incoming.get("disposition") or "").strip().lower()
    winner, other = (
        (incoming, existing)
        if verdict_strength(new_disp) > verdict_strength(old_disp)
        else (existing, incoming)
    )
    merged = copy.deepcopy(winner)
    for key, val in other.items():
        if key not in merged and key != "effect":
            merged[key] = copy.deepcopy(val)
    for list_key in ("covers", "quotes"):
        unioned = _union_list_items(existing.get(list_key), incoming.get(list_key))
        if unioned:
            merged[list_key] = unioned
    reason = _merge_reasons(existing.get("reason"), incoming.get("reason"))
    if reason:
        merged["reason"] = reason
    if str(merged.get("disposition") or "").strip().lower() not in ("changed", "deleted"):
        merged.pop("effect", None)
    return merged


def _upsert_by_keys(rows: list[dict[str, Any]], row: dict[str, Any], keys: tuple[str, ...]) -> None:
    norm = dict(row)
    vals = {k: str(row.get(k) or "").strip() for k in keys}
    for k, v in vals.items():
        if v:
            norm[k] = v
    for idx, existing in enumerate(rows):
        if any(v and str(existing.get(k) or "").strip() == v for k, v in vals.items()):
            rows[idx] = norm
            return
    rows.append(norm)


def _remove_by_keys(
    rows: list[dict[str, Any]], target: str, keys: tuple[str, ...]
) -> list[dict[str, Any]]:
    cleaned = target.strip()
    if not cleaned:
        return rows
    return [r for r in rows if all(str(r.get(k) or "").strip() != cleaned for k in keys)]


@dataclass(frozen=True, slots=True)
class ProvenanceItem:
    item_kind: str
    item_key: str
    source_call_id: str
    phase: str
    prompt_sha256: str = ""
    model_reasoning: str = ""
    parent_call_ids: tuple[str, ...] = ()

    def to_document(self) -> dict[str, Any]:
        return {
            "itemKind": self.item_kind,
            "itemKey": self.item_key,
            "sourceCallId": self.source_call_id,
            "phase": self.phase,
            "promptSha256": self.prompt_sha256,
            "modelReasoning": self.model_reasoning,
            "parentCallIds": list(self.parent_call_ids),
        }


@dataclass(frozen=True, slots=True)
class DispositionFlipRecord:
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
            "beforeDisposition": self.before_disposition,
            "afterDisposition": self.after_disposition,
            "trigger": self.trigger,
            "freshCallId": self.fresh_call_id,
            "freshPromptSha256": self.fresh_prompt_sha256,
        }


@dataclass
class ProvenanceLedger:
    items: list[ProvenanceItem] = field(default_factory=list)
    deterministic_alignments: list[dict[str, Any]] = field(default_factory=list)
    disposition_flips: list[dict[str, Any]] = field(default_factory=list)
    baseline_dispositions: dict[str, str] = field(default_factory=dict)
    started_at: str = field(
        default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    )

    def record(self, item: ProvenanceItem) -> None:
        self.items.append(item)

    def snapshot_baseline_dispositions(self, handoff: Mapping[str, Any]) -> None:
        for subj, disp in extract_dispositions(handoff).items():
            self.baseline_dispositions.setdefault(subj, disp)

    def record_flip(self, flip: DispositionFlipRecord) -> None:
        subj = flip.subject.strip()
        if subj and flip.after_disposition.strip():
            self.baseline_dispositions[subj] = flip.after_disposition.strip()
        self.disposition_flips.append(flip.to_document())

    def verify_handoff_coverage(
        self, handoff: Mapping[str, Any], logged_call_ids: set[str]
    ) -> None:
        by_kind: dict[str, dict[str, ProvenanceItem]] = {"entry": {}, "record": {}, "history": {}}
        for item in self.items:
            by_kind.setdefault(item.item_kind, {})[item.item_key.strip()] = item
        missing: list[str] = []
        for kind, sec in (("entry", "entries"), ("record", "records"), ("history", "history")):
            _check_section_prov(
                handoff.get(sec) or (), by_kind[kind], kind, logged_call_ids, missing
            )
        if missing:
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                "handoff rows lack provenance: " + "; ".join(missing[:8]),
            )


def _check_section_prov(
    rows: Any, index: dict[str, ProvenanceItem], kind: str, logged: set[str], missing: list[str]
) -> None:
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = _section_key(row, kind)
        prov = index.get(key)
        if prov is None:
            missing.append(f"{kind}:{key or '<blank>'} has no provenance")
        elif not prov.phase.startswith("deterministic"):
            if prov.source_call_id not in logged:
                missing.append(f"{kind}:{key} names unlogged call {prov.source_call_id}")
            elif not prov.prompt_sha256:
                missing.append(f"{kind}:{key} lacks prompt digest")


@dataclass(frozen=True, slots=True)
class CallOrigin:
    call_id: str
    phase: str
    prompt_sha256: str
    reasoning: str = ""
    parent_call_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RepairPatchResult:
    applied: bool
    unauthorized_flips: list[tuple[str, str, str]]
    requested_rejudgments: list[dict[str, str]]
    schema_errors: list[str] = field(default_factory=list)


def _section_key(row: Mapping[str, Any], kind: str) -> str:
    if kind == "entry":
        return str(row.get("id") or "").strip()
    if kind == "record":
        return str(row.get("key") or row.get("id") or "").strip()
    return str(row.get("subject") or "").strip()


def extract_dispositions(document: Mapping[str, Any]) -> dict[str, str]:
    return {
        subj: disp
        for row in (document.get("history") or ())
        if isinstance(row, Mapping)
        and (subj := str(row.get("subject") or "").strip())
        and (disp := str(row.get("disposition") or "").strip())
    }


def detect_unauthorized_disposition_flips(
    before: Mapping[str, Any],
    candidate: Mapping[str, Any],
    *,
    baseline_dispositions: Mapping[str, str] | None = None,
) -> list[tuple[str, str, str]]:
    expected = {**extract_dispositions(before), **(baseline_dispositions or {})}
    after = extract_dispositions(candidate)
    return [
        (s, old, after[s])
        for s, old in sorted(expected.items())
        if old and after.get(s) and after[s] != old
    ]


def namespace_call_entries(
    entries: list[dict[str, Any]],
    records: list[dict[str, Any]],
    history_rows: list[dict[str, Any]],
    *,
    call_id: str,
    existing_entry_ids: Iterable[str] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    if not entries:
        return copy.deepcopy(entries), copy.deepcopy(records), copy.deepcopy(history_rows), {}
    m = _CALL_PREFIX_RE.match(call_id.strip())
    prefix = m.group(1) if m else (_SAFE_ID_RE.sub("_", call_id.strip()).strip("_")[:24] or "call")
    used = {str(v) for v in existing_entry_ids if v}
    id_map: dict[str, str] = {}
    namespaced = [_assign_entry_id(copy.deepcopy(raw), prefix, used, id_map) for raw in entries]
    patterns = [
        (
            re.compile(
                r"(?<![A-Za-z0-9_-])((?:membership:)?handoff:)"
                + re.escape(oid)
                + r"(?![A-Za-z0-9_-])"
            ),
            id_map[oid],
        )
        for oid in sorted(id_map, key=len, reverse=True)
    ]
    rewritten_entries = [
        {
            **{
                k: _rewrite_refs(v, id_map, patterns, parent_key=str(k))
                for k, v in e.items()
                if k != "id"
            },
            **({"id": e["id"]} if "id" in e else {}),
        }
        for e in namespaced
    ]
    return (
        rewritten_entries,
        _rewrite_refs(copy.deepcopy(records), id_map, patterns),
        _rewrite_refs(copy.deepcopy(history_rows), id_map, patterns),
        id_map,
    )


def _assign_entry_id(
    entry: dict[str, Any], prefix: str, used: set[str], id_map: dict[str, str]
) -> dict[str, Any]:
    orig = str(entry.get("id") or "").strip()
    if orig:
        cand = orig if orig.startswith(f"{prefix}-") and orig not in used else f"{prefix}-{orig}"
        n = 2
        while cand in used:
            cand = f"{prefix}-{orig}-{n}"
            n += 1
        used.add(cand)
        id_map.setdefault(orig, cand)
        entry["id"] = cand
    return entry


def _rewrite_refs(
    obj: Any,
    id_map: dict[str, str],
    patterns: list[tuple[re.Pattern[str], str]],
    *,
    parent_key: str | None = None,
) -> Any:
    if not id_map:
        return obj
    if isinstance(obj, str):
        if (parent_key == "handoff" or parent_key in _BARE_ID_LIST_KEYS) and obj in id_map:
            return id_map[obj]
        out = obj
        for pat, repl in patterns:
            out = pat.sub(rf"\g<1>{repl}", out)
        return out
    if isinstance(obj, list):
        return [_rewrite_refs(x, id_map, patterns, parent_key=parent_key) for x in obj]
    if isinstance(obj, dict):
        return {k: _rewrite_refs(v, id_map, patterns, parent_key=str(k)) for k, v in obj.items()}
    return obj


@dataclass(frozen=True, slots=True)
class EmittedBatch:
    """One model call's emitted handoff fragments awaiting registration."""

    entries: list[dict[str, Any]] = field(default_factory=list)
    records: list[dict[str, Any]] = field(default_factory=list)
    history_rows: list[dict[str, Any]] = field(default_factory=list)
    allow_disposition_change: bool = False


HANDOFF_RECORD_KEYS: frozenset[str] = frozenset(
    {"key", "kind", "entry", "id", "slug", "fields", "remove", "keep"}
)
HANDOFF_ROW_KEYS: frozenset[str] = frozenset(
    {
        "subject",
        "disposition",
        "reason",
        "items",
        "covers",
        "effect",
        "because",
        "examined",
        "considered",
        "ref",
        "repoint",
        "deferralIds",
        *TEST_KEYS,
    }
)
_HISTORY_NOISE_KEYS: frozenset[str] = frozenset(
    {"id", "kind", "keep", "invariant_id", "notes", "confidence", "reasoning"}
)
_RECORD_NOISE_KEYS: frozenset[str] = frozenset({"notes", "confidence", "reasoning"})


def _levenshtein_le2(a: str, b: str) -> bool:
    """Return True iff edit distance between ``a`` and ``b`` is 1 or 2."""
    if a == b or abs(len(a) - len(b)) > 2:
        return False
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + (ca != cb))
        prev = curr
    return 1 <= prev[-1] <= 2


def _is_protected_key(key: str, *, admitted: frozenset[str], other_section: frozenset[str]) -> bool:
    if key in other_section:
        return True
    return any(_levenshtein_le2(key, target) for target in admitted)


def _slug_from_fields(fields: Any) -> str:
    if not isinstance(fields, Mapping):
        return ""
    for hint in ("document", "title"):
        val = str(fields.get(hint) or "").strip()
        if val:
            safe = _SAFE_ID_RE.sub("-", val.lower()).strip("-")[:48]
            if safe:
                return safe
    return ""


def deterministic_record_key(record: Mapping[str, Any], index_hint: int = 0) -> str:
    """Derive a stable local ``key`` for a handoff record from kind + id/entry/slug."""
    for field_name in ("key", "id", "entry"):
        val = str(record.get(field_name) or "").strip()
        if val:
            return val
    kind = str(record.get("kind") or "record").strip().lower()
    slug = str(record.get("slug") or "").strip() or _slug_from_fields(record.get("fields"))
    return f"{kind}:{slug}" if slug else f"{kind}:{index_hint}"


def normalize_record_for_handoff(
    record: Mapping[str, Any],
    provenance: ProvenanceLedger | None = None,
    *,
    index_hint: int = 0,
) -> dict[str, Any]:
    """Ensure deterministic record ``key``, strip invalid ``keep`` and explicit noise keys."""
    out = copy.deepcopy(dict(record))
    out["key"] = deterministic_record_key(out, index_hint=index_hint)
    kind = str(out.get("kind") or "").strip().lower()
    if "keep" in out and kind and kind not in KEEPABLE_FIELDS:
        stripped = out.pop("keep")
        if provenance is not None:
            provenance.deterministic_alignments.append(
                {
                    "kind": "strip_unsupported_record_keep",
                    "key": out["key"],
                    "record_kind": kind,
                    "stripped_key": "keep",
                    "stripped_value": stripped,
                }
            )
    for k in list(out):
        if (
            k in _RECORD_NOISE_KEYS
            and k not in HANDOFF_RECORD_KEYS
            and not _is_protected_key(
                k, admitted=HANDOFF_RECORD_KEYS, other_section=HANDOFF_ROW_KEYS
            )
        ):
            val = out.pop(k)
            if provenance is not None:
                provenance.deterministic_alignments.append(
                    {
                        "kind": "strip_record_noise_key",
                        "key": out["key"],
                        "stripped_key": k,
                        "stripped_value": val,
                    }
                )
    return out


_BECAUSE_ROW_PREFIXES = ("INV-", *(f"{p}-" for p in RECORD_ROW_PREFIXES))


def normalize_history_row_for_handoff(
    row: Mapping[str, Any], provenance: ProvenanceLedger | None = None
) -> dict[str, Any]:
    """Map ``reasoning -> reason`` when absent and strip explicit non-semantic noise keys only."""
    out = copy.deepcopy(dict(row))
    subj = str(out.get("subject") or "").strip()
    if "because" in out and not out["because"] and not subj.startswith(_BECAUSE_ROW_PREFIXES):
        out.pop("because")
    if "reasoning" in out and not str(out.get("reason") or "").strip():
        out["reason"] = str(out.pop("reasoning") or "").strip()
        if provenance is not None:
            provenance.deterministic_alignments.append(
                {"kind": "map_history_reasoning_to_reason", "subject": subj}
            )
    for k in list(out):
        if (
            k in _HISTORY_NOISE_KEYS
            and k not in HANDOFF_ROW_KEYS
            and not _is_protected_key(k, admitted=HANDOFF_ROW_KEYS, other_section=frozenset())
        ):
            val = out.pop(k)
            if provenance is not None:
                provenance.deterministic_alignments.append(
                    {
                        "kind": "strip_history_noise_key",
                        "subject": subj,
                        "stripped_key": k,
                        "stripped_value": val,
                    }
                )
    return out


def register_emitted(
    draft: HandoffDraft,
    provenance: ProvenanceLedger,
    batch: EmittedBatch,
    origin: CallOrigin,
    *,
    merge_same_pass: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    existing = {str(e.get("id") or "") for e in draft.entries if e.get("id")}
    ns_e, ns_r, ns_h, id_map = namespace_call_entries(
        batch.entries,
        batch.records,
        batch.history_rows,
        call_id=origin.call_id,
        existing_entry_ids=existing,
    )
    norm_r = [
        normalize_record_for_handoff(r, provenance, index_hint=len(draft.records) + idx)
        for idx, r in enumerate(ns_r)
    ]
    norm_h = [normalize_history_row_for_handoff(h, provenance) for h in ns_h]
    _record_batch(draft.upsert_entry, ns_e, "entry", provenance, origin)
    _record_batch(draft.upsert_record, norm_r, "record", provenance, origin)
    _record_batch(
        lambda r: draft.upsert_history(
            r,
            merge_same_pass=merge_same_pass,
            allow_disposition_change=batch.allow_disposition_change,
        ),
        norm_h,
        "history",
        provenance,
        origin,
    )
    return ns_e, norm_r, norm_h, id_map


def _record_batch(
    upsert: Any,
    rows: list[dict[str, Any]],
    kind: str,
    provenance: ProvenanceLedger,
    origin: CallOrigin,
) -> None:
    for row in rows:
        key = _section_key(row, kind)
        if key:
            upsert(row)
            provenance.record(
                ProvenanceItem(
                    kind,
                    key,
                    origin.call_id,
                    origin.phase,
                    origin.prompt_sha256,
                    origin.reasoning,
                    origin.parent_call_ids,
                )
            )


def apply_repair_patch_guarded(
    draft: HandoffDraft, patch: Mapping[str, Any], provenance: ProvenanceLedger, origin: CallOrigin
) -> RepairPatchResult:
    """Apply a repair patch only when keys are valid and zero dispositions flip."""
    errors = _validate_patch_keys(patch)
    if errors:
        return RepairPatchResult(False, [], [], schema_errors=errors)
    before = draft.to_strict_dict()
    provenance.snapshot_baseline_dispositions(before)
    candidate = _build_patched_candidate(draft, patch)
    flips = detect_unauthorized_disposition_flips(
        before, candidate.to_strict_dict(), baseline_dispositions=provenance.baseline_dispositions
    )
    rejudgments = [
        {
            "subject": str(x.get("subject") or "").strip(),
            "trigger": str(x.get("trigger") or "repair"),
        }
        for x in (patch.get("request_fresh_rejudgment_subjects") or ())
        if isinstance(x, dict) and str(x.get("subject") or "").strip()
    ]
    if flips:
        for subj, old, new in flips:
            if not any(r["subject"] == subj for r in rejudgments):
                rejudgments.append({"subject": subj, "trigger": f"blocked_flip:{old}->{new}"})
        return RepairPatchResult(False, flips, rejudgments)
    draft.entries, draft.records, draft.history = (
        candidate.entries,
        candidate.records,
        candidate.history,
    )
    _record_patch_provenance(patch, provenance, origin)
    return RepairPatchResult(True, [], rejudgments)


def _validate_patch_keys(patch: Mapping[str, Any]) -> list[str]:
    errors = [
        f"{s} must be a list"
        for s in _LIST_PATCH_SECTIONS
        if patch.get(s) is not None and not isinstance(patch.get(s), (list, tuple))
    ]
    for kind, sec in (
        ("entry", "upsert_entries"),
        ("record", "upsert_records"),
        ("history", "upsert_history"),
    ):
        for idx, row in enumerate(patch.get(sec) or ()):
            if not isinstance(row, dict) or not _section_key(row, kind):
                errors.append(f"{sec}[{idx}] missing required key")
    return errors


def _apply_removals(cand: HandoffDraft, patch: Mapping[str, Any]) -> None:
    for key, remover in (
        ("remove_entry_ids", cand.remove_entry),
        ("remove_record_keys", cand.remove_record),
        ("remove_history_subjects", cand.remove_history),
    ):
        for item in patch.get(key) or ():
            remover(str(item))


def _build_patched_candidate(draft: HandoffDraft, patch: Mapping[str, Any]) -> HandoffDraft:
    cand = HandoffDraft(
        copy.deepcopy(draft.entries), copy.deepcopy(draft.records), copy.deepcopy(draft.history)
    )
    _apply_removals(cand, patch)
    for key, upserter in (
        ("upsert_entries", cand.upsert_entry),
        ("upsert_records", cand.upsert_record),
    ):
        for row in patch.get(key) or ():
            if isinstance(row, dict):
                upserter(row)
    for row in patch.get("upsert_history") or ():
        if isinstance(row, dict):
            cand.upsert_history(row, allow_disposition_change=True)
    return cand


def _record_patch_provenance(
    patch: Mapping[str, Any], provenance: ProvenanceLedger, origin: CallOrigin
) -> None:
    for kind, sec in (
        ("entry", "upsert_entries"),
        ("record", "upsert_records"),
        ("history", "upsert_history"),
    ):
        for row in patch.get(sec) or ():
            if isinstance(row, dict) and (key := _section_key(row, kind)):
                provenance.record(
                    ProvenanceItem(
                        kind,
                        key,
                        origin.call_id,
                        origin.phase,
                        origin.prompt_sha256,
                        origin.reasoning,
                    )
                )


def write_strict_handoff(
    path: Path, draft: HandoffDraft, provenance: ProvenanceLedger, logged_call_ids: set[str]
) -> dict[str, Any]:
    handoff = draft.to_strict_dict()
    for section in STRICT_HANDOFF_KEYS:
        for item in handoff[section]:
            if isinstance(item, dict):
                for meta in ("source_call_id", "prompt_sha256", "model_reasoning", "_provenance"):
                    item.pop(meta, None)
    for row in handoff["history"]:
        if isinstance(row, dict) and isinstance(row.get("because"), str):
            row["because"] = [row["because"]] if row["because"].strip() else []
    provenance.verify_handoff_coverage(handoff, logged_call_ids)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(handoff, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return handoff


__all__ = [
    "CallOrigin",
    "DispositionFlipRecord",
    "EmittedBatch",
    "HandoffDraft",
    "ProvenanceItem",
    "ProvenanceLedger",
    "RepairPatchResult",
    "apply_repair_patch_guarded",
    "detect_unauthorized_disposition_flips",
    "extract_dispositions",
    "namespace_call_entries",
    "register_emitted",
    "write_strict_handoff",
]
