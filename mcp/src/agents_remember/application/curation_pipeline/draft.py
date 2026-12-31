"""Handoff draft assembly, O(1)-indexed provenance tracking, shared JSON/git IO, and scope guards."""

from __future__ import annotations

import copy
import json
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from agents_remember.application.knowledge_writer import handoff as ar_handoff
from agents_remember.application.knowledge_writer.row_tests import TEST_KEYS
from agents_remember.kernel.atomic_write import atomic_write_text
from agents_remember.models.curation_pipeline import records as _rec
from agents_remember.models.curation_pipeline.records import (
    DispositionFlipRecord,
    ProvenanceItem,
    build_provenance_admission_obs,
    provenance_item_admitted,
)
from agents_remember.models.knowledge_files.documents import RECORD_DIRECTORIES
from agents_remember.models.knowledge_files.ids import RECORD_PREFIXES

Row = dict[str, Any]
HANDOFF_RECORD_KEYS: Final[frozenset[str]] = frozenset(ar_handoff._RECORD_KEYS)
HANDOFF_ROW_KEYS: Final[frozenset[str]] = frozenset(ar_handoff._ROW_KEYS) | frozenset(TEST_KEYS)
RECORD_SUBDIR_BY_PREFIX: Final[dict[str, str]] = {
    **{prefix: RECORD_DIRECTORIES[kind] for kind, prefix in RECORD_PREFIXES.items()},
    "CST": "constraints",
}
_VERDICT_RANK: Final = {"no_impact": 0, "moved": 1, "extended": 2, "changed": 3, "deleted": 4}
_FORBIDDEN_META: Final = frozenset(
    {"source_call_id", "prompt_sha256", "_provenance", "model_reasoning"}
)
DeterministicOrigin = _rec.DeterministicOrigin
ProvenanceAdmissionObs = _rec.ProvenanceAdmissionObs
ProvenanceItemKind = _rec.ProvenanceItemKind
STAGE1_DELETED_UNCARDED_RULE = _rec.STAGE1_DELETED_UNCARDED_RULE
STAGE1_DELETED_UNCARDED_PHASE = _rec.STAGE1_DELETED_UNCARDED_PHASE
deterministic_provenance_exempt = _rec.deterministic_provenance_exempt
is_valid_evidence_digest = _rec.is_valid_evidence_digest


def as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def as_maps(value: Any) -> list[Row]:
    return [dict(x) for x in (value or ()) if isinstance(x, Mapping)]


def sval(mapping: Mapping[str, Any], key: str, default: str = "") -> str:
    return str(mapping.get(key) or default).strip()


def catalog_items(raw: Any) -> list[Row]:
    if isinstance(raw, Mapping):
        return [
            {**dict(v), "id": sval(v, "id", str(k))}
            for k, v in raw.items()
            if isinstance(v, Mapping)
        ]
    return as_maps(raw)


def git_run(repo: Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, check=False, timeout=timeout
    )


def _loads_dict(raw: str | bytes) -> Row:
    try:
        doc = json.loads(raw)
        return doc if isinstance(doc, dict) else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}


def read_json_dict(path: Path) -> Row:
    try:
        return _loads_dict(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except OSError:
        return {}


def git_cat_json(repo: Path, tree_sha: str, rel: str) -> Row:
    p = git_run(repo, "cat-file", "-p", f"{tree_sha}:{rel}", timeout=20)
    return _loads_dict(p.stdout) if p.returncode == 0 else {}


def load_stored_record(memory_root: Path, record_id: str) -> Row | None:
    sub = RECORD_SUBDIR_BY_PREFIX.get(record_id.partition("-")[0])
    folder = memory_root / "knowledge" / sub if sub else None
    if folder is None or not folder.is_dir():
        return None
    for cand in sorted(folder.glob(f"{record_id}*.json")):
        if sval(doc := read_json_dict(cand), "id") == record_id:
            return doc
    return None


def verdict_strength(disposition: str) -> int:
    return _VERDICT_RANK.get(disposition.strip(), -1)


def merge_history_rows(existing: Row, incoming: Row) -> Row:
    inc = verdict_strength(sval(incoming, "disposition")) > verdict_strength(
        sval(existing, "disposition")
    )
    win, lose = copy.deepcopy(incoming if inc else existing), (existing if inc else incoming)
    for lk in ("covers", "quotes"):
        seen: dict[str, Any] = {}
        for grp in (existing.get(lk), incoming.get(lk)):
            for it in grp if isinstance(grp, list) else ():
                seen.setdefault(
                    json.dumps(it, sort_keys=True, ensure_ascii=False), copy.deepcopy(it)
                )
        if seen:
            win[lk] = list(seen.values())
    if win.get("disposition") not in ("changed", "deleted"):
        win.pop("effect", None)
    if not win.get("reason") and lose.get("reason"):
        win["reason"] = lose["reason"]
    return win


def deterministic_record_key(record: Mapping[str, Any], index_hint: int = 0) -> str:
    for name in ("id", "key", "entry", "slug"):
        if val := sval(record, name):
            return val
    kind, flds = sval(record, "kind", "record").lower(), as_map(record.get("fields"))
    title = (sval(flds, "title") or sval(flds, "document")).lower()
    slug = "".join(c if c.isalnum() or c in ("_", "-") else "-" for c in title).strip("-")
    return f"{kind}-{slug[:32] or index_hint}"


def _clean_meta(obj: Any) -> Any:
    if isinstance(obj, list):
        return [_clean_meta(x) for x in obj]
    if isinstance(obj, Mapping):
        return {str(k): _clean_meta(v) for k, v in obj.items() if str(k) not in _FORBIDDEN_META}
    return copy.deepcopy(obj)


@dataclass
class HandoffDraft:
    entries: list[Row] = field(default_factory=list)
    records: list[Row] = field(default_factory=list)
    history: list[Row] = field(default_factory=list)
    _entry_idx: dict[str, int] = field(default_factory=dict, init=False, repr=False, compare=False)
    _rec_key_idx: dict[str, int] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _rec_id_idx: dict[str, int] = field(default_factory=dict, init=False, repr=False, compare=False)
    _hist_idx: dict[str, int] = field(default_factory=dict, init=False, repr=False, compare=False)
    _lens: tuple[int, int, int] = field(default=(0, 0, 0), init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self._rebuild_indices()

    def _rebuild_indices(self) -> None:
        self._entry_idx = {k: i for i, e in enumerate(self.entries) if (k := sval(e, "id"))}
        self._rec_key_idx = {deterministic_record_key(r, i): i for i, r in enumerate(self.records)}
        self._rec_id_idx = {k: i for i, r in enumerate(self.records) if (k := sval(r, "id"))}
        self._hist_idx = {k: i for i, h in enumerate(self.history) if (k := sval(h, "subject"))}
        self._lens = (len(self.entries), len(self.records), len(self.history))

    def _sync_if_mutated(self) -> None:
        if self._lens != (len(self.entries), len(self.records), len(self.history)):
            self._rebuild_indices()

    def replace_from(self, other: HandoffDraft) -> None:
        self.entries, self.records, self.history = other.entries, other.records, other.history
        self._rebuild_indices()

    def to_strict_dict(self) -> Row:
        es = [_clean_meta(e) for e in self.entries]
        rs = [_clean_meta(r) for r in self.records]
        hs = [_clean_meta(h) for h in self.history]
        return {"entries": es, "records": rs, "history": hs}

    def upsert_entry(self, entry: Mapping[str, Any]) -> None:
        self._sync_if_mutated()
        c = _clean_meta(dict(entry))
        eid = sval(c, "id")
        if (
            eid
            and (pos := self._entry_idx.get(eid)) is not None
            and sval(self.entries[pos], "id") == eid
        ):
            self.entries[pos] = c
            return
        self.entries.append(c)
        if eid:
            self._entry_idx[eid] = len(self.entries) - 1
        self._lens = (len(self.entries), len(self.records), len(self.history))

    def remove_entry(self, entry_id: str) -> bool:
        self._sync_if_mutated()
        t = entry_id.strip()
        if t not in self._entry_idx:
            return False
        self.entries = [e for e in self.entries if sval(e, "id") != t]
        self._rebuild_indices()
        return True

    def upsert_record(self, record: Mapping[str, Any]) -> None:
        self._sync_if_mutated()
        c = _clean_meta(dict(record))
        key, rid = deterministic_record_key(c, len(self.records)), sval(c, "id")
        if rid:
            c["key"] = rid
            key = rid
        else:
            c.setdefault("key", key)
        pos = self._rec_id_idx.get(rid) if rid else None
        if pos is None:
            pos = self._rec_key_idx.get(key)
        if pos is not None and (
            deterministic_record_key(self.records[pos], pos) == key
            or (bool(rid) and sval(self.records[pos], "id") == rid)
        ):
            self.records[pos] = c
            self._rec_key_idx[key] = pos
            if rid:
                self._rec_id_idx[rid] = pos
            return
        self.records.append(c)
        idx = len(self.records) - 1
        self._rec_key_idx[key] = idx
        if rid:
            self._rec_id_idx[rid] = idx
        self._lens = (len(self.entries), len(self.records), len(self.history))

    def remove_record(self, key_or_id: str) -> bool:
        self._sync_if_mutated()
        t = key_or_id.strip()
        if t not in self._rec_key_idx and t not in self._rec_id_idx:
            return False
        self.records = [
            r
            for i, r in enumerate(self.records)
            if deterministic_record_key(r, i) != t and sval(r, "id") != t
        ]
        self._rebuild_indices()
        return True

    def upsert_history(
        self,
        row: Mapping[str, Any],
        *,
        allow_disposition_change: bool = False,
        merge_same_pass: bool = False,
    ) -> None:
        del allow_disposition_change
        self._sync_if_mutated()
        c, subj = _clean_meta(dict(row)), sval(row, "subject")
        pos = self._hist_idx.get(subj)
        if pos is not None and sval(self.history[pos], "subject") == subj:
            ex = self.history[pos]
            if merge_same_pass:
                self.history[pos] = merge_history_rows(ex, c)
                return
            self.history[pos] = c
            return
        self.history.append(c)
        if subj:
            self._hist_idx[subj] = len(self.history) - 1
        self._lens = (len(self.entries), len(self.records), len(self.history))

    def remove_history(self, subject: str) -> bool:
        self._sync_if_mutated()
        t = subject.strip()
        if t not in self._hist_idx:
            return False
        self.history = [h for h in self.history if sval(h, "subject") != t]
        self._rebuild_indices()
        return True


@dataclass
class ProvenanceLedger:
    items: list[ProvenanceItem] = field(default_factory=list)
    deterministic_alignments: list[Row] = field(default_factory=list)
    disposition_flips: list[Row] = field(default_factory=list)
    baseline_dispositions: dict[str, str] = field(default_factory=dict)
    started_at: str = field(
        default_factory=lambda: datetime.now(UTC).isoformat().replace("+00:00", "Z")
    )
    _idx: dict[tuple[str, str], int] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _item_len: int = field(default=0, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self._rebuild_idx()

    def _rebuild_idx(self) -> None:
        self._idx = {(it.item_kind, it.item_key): i for i, it in enumerate(self.items)}
        self._item_len = len(self.items)

    def record(self, item: ProvenanceItem) -> None:
        if self._item_len != len(self.items):
            self._rebuild_idx()
        key = (item.item_kind, item.item_key)
        if (pos := self._idx.get(key)) is not None:
            self.items[pos] = item
            return
        self.items.append(item)
        self._idx[key] = len(self.items) - 1
        self._item_len = len(self.items)

    def remove(self, item_kind: str, item_key: str) -> bool:
        if self._item_len != len(self.items):
            self._rebuild_idx()
        if (item_kind, item_key) not in self._idx:
            return False
        self.items = [
            it for it in self.items if (it.item_kind, it.item_key) != (item_kind, item_key)
        ]
        self._rebuild_idx()
        return True

    def snapshot_baseline_dispositions(self, handoff: Mapping[str, Any]) -> None:
        for subj, disp in extract_dispositions(handoff).items():
            self.baseline_dispositions.setdefault(subj, disp)

    def record_flip(self, flip: DispositionFlipRecord | Mapping[str, Any]) -> None:
        doc = flip.to_document() if isinstance(flip, DispositionFlipRecord) else dict(flip)
        self.disposition_flips.append(doc)

    def verify_handoff_coverage(
        self, handoff: Mapping[str, Any], logged_call_ids: set[str]
    ) -> list[str]:
        if self._item_len != len(self.items):
            self._rebuild_idx()
        es, rs, hs = (
            as_maps(handoff.get("entries")),
            as_maps(handoff.get("records")),
            as_maps(handoff.get("history")),
        )
        hist_disp = {k: sval(h, "disposition") for h in hs if (k := sval(h, "subject"))}
        checks = [("entry", k) for e in es if (k := sval(e, "id"))]
        checks += [("record", deterministic_record_key(r, i)) for i, r in enumerate(rs)]
        checks += [("history", k) for h in hs if (k := sval(h, "subject"))]
        missing: list[str] = []
        for kind, key in checks:
            pos = self._idx.get((kind, key))
            item = None if pos is None else self.items[pos]
            disp = hist_disp.get(key, "") if kind == "history" else ""
            obs = build_provenance_admission_obs(kind, key, item, logged_call_ids, disp)
            if provenance_item_admitted(obs):
                continue
            if item is None:
                missing.append(f"missing provenance for {kind}:{key}")
            elif item.deterministic is not None:
                missing.append(
                    f"disallowed deterministic provenance ({item.deterministic.rule}) for {kind}:{key}"
                )
            else:
                cid = item.source_call_id or "<empty>"
                missing.append(f"unlogged source_call_id {cid} for {kind}:{key}")
        return missing


@dataclass(frozen=True, slots=True)
class CallOrigin:
    call_id: str
    phase: str
    prompt_sha256: str
    reasoning: str = ""
    parent_call_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EmittedBatch:
    entries: list[Row] = field(default_factory=list)
    records: list[Row] = field(default_factory=list)
    history_rows: list[Row] = field(default_factory=list)
    allow_disposition_change: bool = False


@dataclass(frozen=True, slots=True)
class PatchScope:
    """Explicit per-operation authority bounds for scoped repair patches."""

    allowed_record_ids: frozenset[str]
    allowed_history_subjects: frozenset[str]
    allowed_rejudgment_subjects: frozenset[str] = frozenset()
    allowed_entry_ids: frozenset[str] | None = None
    allowed_remove_history_subjects: frozenset[str] | None = None
    allow_removals: bool = False


@dataclass(frozen=True, slots=True)
class RepairPatchResult:
    applied: bool
    requested_rejudgments: list[Row] = field(default_factory=list)
    schema_errors: list[str] = field(default_factory=list)


def extract_dispositions(document: Mapping[str, Any]) -> dict[str, str]:
    return {
        s: d
        for r in as_maps(document.get("history"))
        if (s := sval(r, "subject")) and (d := sval(r, "disposition"))
    }


def _check_patch_scope(patch: Mapping[str, Any], scope: PatchScope) -> list[str]:
    errs: list[str] = []
    str_rules = (
        ("remove_entry_ids", scope.allowed_entry_ids or frozenset()),
        ("remove_record_keys", scope.allowed_record_ids),
        ("remove_history_subjects", scope.allowed_history_subjects),
    )
    for key, allowed in str_rules:
        errs.extend(
            f"unauthorized {key}: {val!r}"
            for val in (patch.get(key) or ())
            if isinstance(val, str) and val.strip() not in allowed
        )
    row_rules = (
        ("upsert_entries", ("invariant_id", "invariant"), scope.allowed_record_ids),
        ("upsert_records", ("id", "key"), scope.allowed_record_ids),
        ("upsert_history", ("subject",), scope.allowed_history_subjects),
        ("request_fresh_rejudgment_subjects", ("subject",), scope.allowed_rejudgment_subjects),
    )
    for key, flds, allowed in row_rules:
        for row in as_maps(patch.get(key)):
            raw_val = next((v for f in flds if (v := sval(row, f))), "")
            val = raw_val.removeprefix("handoff:") if key == "upsert_entries" else raw_val
            if not val or val not in allowed:
                errs.append(f"unauthorized {key}: {val!r}")
    return errs


def _record_origins(
    prov: ProvenanceLedger, entries: Any, records: Any, history: Any, o: CallOrigin
) -> None:
    es, rs, hs = as_maps(entries), as_maps(records), as_maps(history)
    pairs = [("entry", sval(e, "id")) for e in es]
    pairs += [("record", deterministic_record_key(r, i)) for i, r in enumerate(rs)]
    pairs += [("history", sval(h, "subject")) for h in hs]
    for kind, key in pairs:
        if key:
            it = ProvenanceItem(
                kind, key, o.call_id, o.phase, o.prompt_sha256, o.reasoning, o.parent_call_ids
            )
            prov.record(it)


def register_emitted(
    draft: HandoffDraft,
    prov: ProvenanceLedger,
    batch: EmittedBatch,
    origin: CallOrigin,
    *,
    merge_same_pass: bool = False,
) -> tuple[list[Row], list[Row], list[Row]]:
    em_e = [_clean_meta(e) for e in as_maps(batch.entries)]
    for e in em_e:
        draft.upsert_entry(e)
    em_r = [_clean_meta(r) for r in as_maps(batch.records)]
    for i, r in enumerate(em_r):
        if rid := sval(r, "id"):
            r["key"] = rid
        else:
            r.setdefault("key", deterministic_record_key(r, len(draft.records) + i))
        draft.upsert_record(r)
    em_h = [_clean_meta(h) for h in as_maps(batch.history_rows)]
    for h in em_h:
        draft.upsert_history(
            h,
            allow_disposition_change=batch.allow_disposition_change,
            merge_same_pass=merge_same_pass,
        )
    _record_origins(prov, em_e, em_r, em_h, origin)
    return em_e, em_r, em_h


def _stage_patch(draft: HandoffDraft, patch: Mapping[str, Any]) -> HandoffDraft:
    staged = copy.deepcopy(draft)
    rm_ops = (
        ("remove_entry_ids", staged.remove_entry),
        ("remove_record_keys", staged.remove_record),
        ("remove_history_subjects", staged.remove_history),
    )
    for key, fn in rm_ops:
        for val in patch.get(key) or ():
            if isinstance(val, str):
                fn(val)
    for e in as_maps(patch.get("upsert_entries")):
        staged.upsert_entry(e)
    for r in as_maps(patch.get("upsert_records")):
        staged.upsert_record(r)
    for h in as_maps(patch.get("upsert_history")):
        staged.upsert_history(h, allow_disposition_change=True)
    return staged


def _draft_owner_conflicts(draft: HandoffDraft, patch: Mapping[str, Any]) -> list[str]:
    ex_e = {
        k: (sval(e, "invariant_id") or sval(e, "invariant"), sval(e, "title"))
        for e in draft.entries
        if (k := sval(e, "id"))
    }
    ex_r = {
        k: (sval(r, "kind"), sval(r, "id"))
        for r in draft.records
        if (k := sval(r, "key") or sval(r, "id"))
    }
    errs: list[str] = []
    for e in as_maps(patch.get("upsert_entries")):
        if not (eid := sval(e, "id")):
            continue
        inv, tit = sval(e, "invariant_id") or sval(e, "invariant"), sval(e, "title")
        if eid in ex_e and (ex_e[eid][0] != inv or (not inv and ex_e[eid][1] != tit)):
            errs.append(
                f"entry handle conflict on {eid!r}: owned by {ex_e[eid][0] or ex_e[eid][1]!r}"
            )
        elif eid in ex_r:
            errs.append(f"entry handle conflict on {eid!r}: collides with record key")
    for r in as_maps(patch.get("upsert_records")):
        if sval(r, "id") or not (rk := sval(r, "key")):
            continue
        if rk in ex_r and ex_r[rk] != (sval(r, "kind"), ""):
            errs.append(f"record handle conflict on {rk!r}: owned by {ex_r[rk][0]!r}")
        elif rk in ex_e:
            errs.append(f"record handle conflict on {rk!r}: collides with entry id")
    return errs


def _apply_patch_core(
    draft: HandoffDraft,
    patch: Mapping[str, Any],
    provenance: ProvenanceLedger,
    origin: CallOrigin,
    removals: tuple[frozenset[str], frozenset[str], frozenset[str]],
) -> RepairPatchResult:
    rm_keys, rm_entries, rm_hist = removals
    rm_errs = [
        f"unauthorized {k}: {v!r}"
        for k, ok in (
            ("remove_record_keys", rm_keys),
            ("remove_entry_ids", rm_entries),
            ("remove_history_subjects", rm_hist),
        )
        for v in (patch.get(k) or ())
        if isinstance(v, str) and v.strip() not in ok
    ]
    if errs := [*rm_errs, *_draft_owner_conflicts(draft, patch)]:
        return RepairPatchResult(False, schema_errors=errs)
    before, staged = draft.to_strict_dict(), _stage_patch(draft, patch)
    rejudges = [
        r for r in as_maps(patch.get("request_fresh_rejudgment_subjects")) if sval(r, "subject")
    ]
    base_d = {**extract_dispositions(before), **dict(provenance.baseline_dispositions)}
    cand_d = extract_dispositions(staged.to_strict_dict())
    for subj in sorted(set(base_d) | set(cand_d)):
        old_d, new_d = base_d.get(subj), cand_d.get(subj)
        if old_d and new_d != old_d:
            rec = DispositionFlipRecord(
                origin.phase,
                subj,
                old_d,
                new_d or "<removed>",
                "repair_patch",
                origin.call_id,
                origin.prompt_sha256,
            )
            provenance.record_flip(rec)
        if new_d is None:
            provenance.baseline_dispositions.pop(subj, None)
        else:
            provenance.baseline_dispositions[subj] = new_d
    draft.replace_from(staged)
    for kind, key_name in (
        ("entry", "remove_entry_ids"),
        ("record", "remove_record_keys"),
        ("history", "remove_history_subjects"),
    ):
        for val in patch.get(key_name) or ():
            if isinstance(val, str) and (cleaned := val.strip()):
                provenance.remove(kind, cleaned)
    es, rs, hs = (
        patch.get("upsert_entries"),
        patch.get("upsert_records"),
        patch.get("upsert_history"),
    )
    _record_origins(provenance, es, rs, hs, origin)
    return RepairPatchResult(True, requested_rejudgments=rejudges)


def apply_scoped_repair_patch(
    draft: HandoffDraft,
    patch: Mapping[str, Any],
    provenance: ProvenanceLedger,
    origin: CallOrigin,
    scope: PatchScope,
) -> RepairPatchResult:
    if serrs := _check_patch_scope(patch, scope):
        return RepairPatchResult(False, schema_errors=serrs)
    rm_k = scope.allowed_record_ids if scope.allow_removals else frozenset()
    rm_e = (scope.allowed_entry_ids or frozenset()) if scope.allow_removals else frozenset()
    rm_h = (
        scope.allowed_remove_history_subjects & scope.allowed_history_subjects
        if scope.allowed_remove_history_subjects is not None
        else (
            scope.allowed_history_subjects
            if scope.allow_removals
            else frozenset(s for s in scope.allowed_history_subjects if not s.startswith("INV-"))
        )
    )
    return _apply_patch_core(draft, patch, provenance, origin, (rm_k, rm_e, rm_h))


def apply_repair_patch(
    draft: HandoffDraft,
    patch: Mapping[str, Any],
    provenance: ProvenanceLedger,
    origin: CallOrigin,
    *,
    allowed_remove_history_subjects: frozenset[str] = frozenset(),
) -> RepairPatchResult:
    return _apply_patch_core(
        draft,
        patch,
        provenance,
        origin,
        (frozenset(), frozenset(), allowed_remove_history_subjects),
    )


def write_strict_handoff(
    path: Path, draft: HandoffDraft, provenance: ProvenanceLedger, logged_call_ids: set[str]
) -> Row:
    doc = draft.to_strict_dict()
    if missing := provenance.verify_handoff_coverage(doc, logged_call_ids):
        raise ValueError(f"handoff provenance incomplete: {'; '.join(missing[:5])}")
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    return doc
