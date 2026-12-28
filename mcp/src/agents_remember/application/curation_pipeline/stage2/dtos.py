"""Stage 2/3 typed identifier DTOs, opaque local handle allocator, and AR decoder validation."""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator

from agents_remember.application.knowledge_writer import handoff as ar_handoff
from agents_remember.application.knowledge_writer import stands_on_patch as _sop
from agents_remember.application.knowledge_writer.record_keep import read_entry_keep_and_scope
from agents_remember.application.knowledge_writer.rule_titles import read_title
from agents_remember.models.curation_pipeline.contracts import ValidationProblem, ValidationSection
from agents_remember.models.knowledge_files.history import Because
from agents_remember.models.knowledge_files.ids import RECORD_PREFIXES

from ..draft import HANDOFF_RECORD_KEYS, HandoffDraft, Row, as_map, as_maps, sval

_RECORD_PFXS: Final[frozenset[str]] = frozenset(RECORD_PREFIXES.values()) | frozenset({"CST"})
STAGE2_ALLOWED_RECORD_KINDS: Final[frozenset[str]] = frozenset(RECORD_PREFIXES)
_BECAUSE_ADAPTER: Final = TypeAdapter(Annotated[tuple[Because, ...], Field(min_length=1)])


@dataclass
class ProblemBag:
    target: str = ""
    section: ValidationSection = "history"
    items: list[ValidationProblem] = field(default_factory=list)

    def add(
        self, code: str, msg: str, fld: str | None = None, idx: int | None = None, **kw: Any
    ) -> None:
        self.items.append(
            ValidationProblem(
                code=code,
                where_section=kw.get("sec") or self.section,
                where_index=idx,
                where_field=fld,
                target_id=self.target or None,
                expected_kind=kw.get("exp"),
                observed_kind=kw.get("obs"),
                message=msg,
            )
        )

    def extend(self, probs: Sequence[ValidationProblem]) -> None:
        self.items.extend(probs)

    def format(self) -> str | None:
        return format_validation_problems(self.items) if self.items else None


def _is_stored_id(value: str) -> bool:
    pfx, sep, body = value.partition("-")
    return bool(sep and pfx in _RECORD_PFXS and body and all(c.isalnum() for c in body))


class StoredId(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(min_length=1)

    @field_validator("id")
    @classmethod
    def _validate(cls, v: str) -> str:
        c = v.strip()
        if c.startswith(("handoff:", "membership:")) or not _is_stored_id(c):
            raise ValueError(f"invalid StoredId: {v!r}")
        return c

    @property
    def prefix(self) -> str:
        return self.id.partition("-")[0]


class ProposalRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    handle: str = Field(min_length=1)

    @field_validator("handle")
    @classmethod
    def _validate(cls, v: str) -> str:
        c = v.strip().removeprefix("handoff:")
        if not c or _is_stored_id(c) or any(ch.isspace() for ch in c):
            raise ValueError(f"invalid ProposalRef handle: {v!r}")
        return c

    def as_handoff_ref(self) -> str:
        return f"handoff:{self.handle}"


class EvidenceRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    scheme: Literal["code", "memory", "task"]
    path: str = Field(min_length=1)

    @field_validator("path")
    @classmethod
    def _validate(cls, v: str) -> str:
        c = v.strip()
        parts = c.split("/")
        if not c or "\\" in c or c.startswith("/") or any(s in ("", ".", "..") for s in parts):
            raise ValueError(f"EvidenceRef path must be relative POSIX: {v!r}")
        return c

    def render(self) -> str:
        return f"{self.scheme}:{self.path}"

    @classmethod
    def parse(cls, raw: str) -> EvidenceRef:
        scheme, sep, path = raw.strip().partition(":")
        if not sep:
            raise ValueError(f"EvidenceRef missing scheme prefix: {raw!r}")
        return cls.model_validate({"scheme": scheme, "path": path})


def _rw_token(val: str, amap: Mapping[str, str]) -> str:
    for pfx in ("membership:handoff:", "handoff:"):
        if val.startswith(pfx) and (tail := val[len(pfx) :]) in amap:
            return f"{pfx}{amap[tail]}"
    return val


def _extract_handle_seq(handle: str, tag: str) -> int:
    pfx = f"{tag}-"
    tail = handle.removeprefix(pfx) if handle.startswith(pfx) else ""
    return int(tail) if tail.isdigit() else 0


def _entry_owner(entry: Mapping[str, Any]) -> tuple[str, str]:
    if inv := sval(entry, "invariant_id") or sval(entry, "invariant"):
        return ("entry", f"inv:{inv}")
    return ("entry", f"new:{sval(entry, 'title')}")


def _record_owner(record: Mapping[str, Any]) -> tuple[str, str]:
    if rid := sval(record, "id"):
        return ("record", f"id:{rid}")
    flds = as_map(record.get("fields"))
    disc = sval(record, "title") or next(
        (v for k in ("title", "name", "proposition") if (v := sval(flds, k))), ""
    )
    return ("record", f"{sval(record, 'kind')}:{disc}")


def owned_handoff_handles_for_subject(
    subject: str, entries: Sequence[Mapping[str, Any]], *, require_sidecar: bool = False
) -> frozenset[str]:
    if not subject:
        return frozenset()
    elig = [e for e in entries if not require_sidecar or e.get("target") or e.get("proofs")]
    if subject.startswith("handoff:"):
        author = subject.removeprefix("handoff:").strip()
        if author not in {
            k for e in entries if (k := sval(e, "id")) and not sval(e, "invariant_id")
        }:
            return frozenset()
        return frozenset(
            k
            for e in elig
            if (k := sval(e, "id")) and (k == author or sval(e, "invariant_id") == subject)
        )
    return frozenset(k for e in elig if (k := sval(e, "id")) and sval(e, "invariant_id") == subject)


class LocalHandleAllocator:
    """Allocates deterministic opaque local handles once per logical item, resumable across rounds."""

    def __init__(
        self,
        *,
        run_tag: str = "p",
        start_counter: int = 0,
        existing_map: Mapping[str, str] | None = None,
        reserved_handles: Sequence[str] = (),
        owners: Mapping[str, tuple[str, str]] | None = None,
    ) -> None:
        self._tag = "".join(c for c in run_tag if c.isalnum() or c in ("_", "-")) or "p"
        self._by_key = {k: ProposalRef(handle=v) for k, v in (existing_map or {}).items()}
        self._owners = {
            h.removeprefix("handoff:").strip(): (str(v[0]), str(v[1]))
            for h, v in (owners or {}).items()
            if h and h.strip()
        }
        res = {h.removeprefix("handoff:").strip() for h in reserved_handles if h and h.strip()}
        self._used = {r.handle for r in self._by_key.values()} | set(self._owners) | res
        seqs = [_extract_handle_seq(h, self._tag) for h in self._used]
        self._counter = max([start_counter, *seqs], default=0)

    @classmethod
    def from_draft(
        cls, draft: HandoffDraft, *, run_tag: str = "s3", state: Mapping[str, Any] | None = None
    ) -> LocalHandleAllocator:
        reserved = [
            *(k for e in draft.entries if (k := sval(e, "id"))),
            *(k for r in draft.records if (k := sval(r, "key"))),
        ]
        st = as_map(state)
        raw_map = {str(k): str(v) for k, v in as_map(st.get("byKey")).items() if k and v}
        owns = {
            str(k): (str(v[0]), str(v[1]))
            for k, v in as_map(st.get("owners")).items()
            if k and isinstance(v, (list, tuple)) and len(v) == 2
        }
        owns |= {k: _entry_owner(e) for e in draft.entries if (k := sval(e, "id"))}
        owns |= {
            k: _record_owner(r) for r in draft.records if (k := sval(r, "key") or sval(r, "id"))
        }
        return cls(
            run_tag=sval(st, "runTag", run_tag),
            start_counter=int(st.get("counter") or 0),
            existing_map=raw_map,
            reserved_handles=reserved,
            owners=owns,
        )

    def to_state(self) -> Row:
        by_k = {k: ref.handle for k, ref in sorted(self._by_key.items())}
        owns = {h: [k, o] for h, (k, o) in sorted(self._owners.items())}
        return {"runTag": self._tag, "counter": self._counter, "byKey": by_k, "owners": owns}

    def allocate(self, logical_key: str, *, owner: tuple[str, str] | None = None) -> ProposalRef:
        if not (key := logical_key.strip()):
            raise ValueError("logical_key must be non-empty")
        if existing := self._by_key.get(key):
            if owner is not None and existing.handle not in self._owners:
                self._owners[existing.handle] = owner
            return existing
        while True:
            self._counter += 1
            cand = f"{self._tag}-{self._counter:04d}"
            if cand not in self._used:
                ref = ProposalRef(handle=cand)
                self._by_key[key] = ref
                self._used.add(cand)
                if owner is not None:
                    self._owners[cand] = owner
                return ref

    def _bind_entries(
        self, scope: str, entries: Sequence[Mapping[str, Any]]
    ) -> tuple[list[Row], dict[str, str]]:
        amap, bound_e = dict[str, str](), []
        for idx, raw_e in enumerate(entries):
            e, raw_id = copy.deepcopy(dict(raw_e)), sval(raw_e, "id", f"entry-{idx}")
            if raw_id in amap:
                raise ValueError(f"duplicate raw entry id {raw_id!r} in scope {scope!r}")
            own = _entry_owner(e)
            if raw_id in self._used and self._owners.get(raw_id) == own:
                amap[raw_id], e["id"] = raw_id, raw_id
                bound_e.append(e)
                continue
            disc = sval(e, "invariant_id") or sval(e, "invariant") or sval(e, "title")
            ekey = f"{scope}::{disc}::entry::{raw_id}" if disc else f"{scope}::entry::{raw_id}"
            ref = self.allocate(ekey, owner=own)
            amap[raw_id], e["id"] = ref.handle, ref.handle
            bound_e.append(e)
        return bound_e, amap

    def _bind_records(
        self, scope: str, records: Sequence[Mapping[str, Any]], amap: Mapping[str, str]
    ) -> list[Row]:
        recs, seen_raw = list[Row](), set[str]()
        for idx, raw_r in enumerate(records):
            r = copy.deepcopy(dict(raw_r))
            if rid := sval(r, "id"):
                sid = StoredId(id=rid)
                r["id"], r["key"] = sid.id, sid.id
            else:
                rkey = sval(r, "key", f"record-{idx}")
                if rkey in seen_raw:
                    raise ValueError(f"duplicate raw record key {rkey!r} in scope {scope!r}")
                seen_raw.add(rkey)
                own = _record_owner(r)
                kstr = (
                    f"{scope}::{own[1]}::record::{rkey}" if own[1] else f"{scope}::record::{rkey}"
                )
                reuse = rkey in self._used and self._owners.get(rkey) == own
                r["key"] = rkey if reuse else self.allocate(kstr, owner=own).handle
            if amap:
                if isinstance(r.get("entry"), str) and r["entry"] in amap:
                    r["entry"] = amap[r["entry"]]
                if isinstance(f := r.get("fields"), dict) and isinstance(
                    ms := f.get("members"), list
                ):
                    f["members"] = [_rw_token(m, amap) if isinstance(m, str) else m for m in ms]
            recs.append(r)
        return recs

    def _rewrite_cover(self, cov: Any, subj: str, amap: Mapping[str, str]) -> Any:
        if not (isinstance(cov, dict) and isinstance(cov.get("handoff"), str)):
            return cov
        raw_h = cov["handoff"]
        mapped = amap.get(raw_h, raw_h)
        if mapped != raw_h and self._owners.get(raw_h) == ("entry", f"inv:{subj}"):
            return cov
        return {**cov, "handoff": mapped}

    def bind_item_handles(
        self,
        scope: str,
        entries: Sequence[Mapping[str, Any]],
        records: Sequence[Mapping[str, Any]],
        history_rows: Sequence[Mapping[str, Any]],
    ) -> tuple[list[Row], list[Row], list[Row], dict[str, str]]:
        bound_e, amap = self._bind_entries(scope, entries)
        recs = self._bind_records(scope, records, amap)
        hist = [copy.deepcopy(dict(h)) for h in history_rows]
        if amap:
            for h in hist:
                subj = sval(h, "subject")
                if isinstance(h.get("subject"), str):
                    h["subject"] = _rw_token(h["subject"], amap)
                if isinstance(covs := h.get("covers"), list):
                    h["covers"] = [self._rewrite_cover(c, subj, amap) for c in covs]
        return bound_e, recs, hist, amap


def validate_title_problem(
    raw: Mapping[str, Any],
    *,
    new_rule: bool,
    section: ValidationSection = "entries",
    index: int | None = None,
    target_id: str | None = None,
) -> ValidationProblem | None:
    _, err = read_title(raw, new_rule=new_rule)
    if err is None:
        return None
    obs = type(raw.get("title")).__name__ if "title" in raw else "missing"
    bag = ProblemBag(target_id or "", section)
    bag.add("invalid_title", err, "title", index, exp="single-line string <= 80 chars", obs=obs)
    return bag.items[0]


def _check_one_cover(
    bag: ProblemBag, i: int, cov: Any, ctx: tuple[frozenset[str], frozenset[str], str]
) -> None:
    owned_ids, owned_ho, disp = ctx
    if isinstance(cov, str):
        if cov.strip() not in owned_ids:
            bag.add("foreign_cover_id", f"covers[{i}] foreign entry ID", "covers", i)
    elif not isinstance(cov, Mapping):
        kw = {"obs": type(cov).__name__}
        bag.add("invalid_cover_shape", f"covers[{i}] must be str/obj", "covers", i, **kw)
    elif ("id" in cov) == ("handoff" in cov):
        bag.add("invalid_cover_discriminator", f"covers[{i}] needs id or handoff", "covers", i)
    elif "id" in cov:
        if sval(cov, "id") not in owned_ids:
            bag.add("foreign_cover_id", f"covers[{i}].id not owned by {bag.target}", "covers", i)
    elif disp in ("moved", "no_impact"):
        bag.add("dangling_handoff_cover", f"covers[{i}] forbids handoff on {disp!r}", "covers", i)
    elif sval(cov, "handoff") not in owned_ho:
        bag.add("unknown_handoff_cover", f"covers[{i}].handoff not in entries", "covers", i)


def validate_covers_ownership(
    covers: Any,
    *,
    subject: str,
    owned_entry_ids: frozenset[str],
    owned_handoff_handles: frozenset[str] = frozenset(),
    disposition: str = "",
) -> list[ValidationProblem]:
    bag = ProblemBag(subject, "history")
    if not isinstance(covers, list):
        obs = type(covers).__name__
        bag.add("invalid_covers_shape", "covers must be a list", "covers", exp="list", obs=obs)
        return bag.items
    ctx = (owned_entry_ids, owned_handoff_handles, disposition)
    for i, cov in enumerate(covers):
        _check_one_cover(bag, i, cov, ctx)
    return bag.items


def validate_because_problems(
    row: Mapping[str, Any], *, subject: str, index: int = 0
) -> list[ValidationProblem]:
    if "because" not in row or row["because"] is None:
        return []
    raw, bag = row["because"], ProblemBag(subject, "history")
    if subject.startswith("FAM-"):
        if raw:
            msg = f"{subject} forbids non-empty because"
            bag.add("family_because_forbidden", msg, "because", index)
        return bag.items
    try:
        _BECAUSE_ADAPTER.validate_python(raw)
    except ValidationError:
        msg = "because must be DEC-* or RequirementReference"
        bag.add("invalid_because", msg, "because", index)
    return bag.items


def validate_handoff_payload_problems(
    entries: Sequence[Mapping[str, Any]],
    records: Sequence[Mapping[str, Any]],
    history: Sequence[Mapping[str, Any]],
) -> list[ValidationProblem]:
    norm_r = [
        {**r, "key": sval(r, "key") or sval(r, "id") or f"r{i}"} for i, r in enumerate(records)
    ]
    _, probs = ar_handoff.read_handoff_shapes(
        {"entries": list(entries), "records": norm_r, "history": list(history)}
    )
    return [p.to_validation_problem() for p in probs]


def validate_entry_problems(
    entry: Mapping[str, Any], *, subject: str, new_rule: bool, index: int = 0
) -> list[ValidationProblem]:
    bag = ProblemBag(subject, "entries")
    if (new_rule or "title" in entry) and (
        tp := validate_title_problem(entry, new_rule=new_rule, index=index, target_id=subject)
    ):
        bag.items.append(tp)
    if isinstance(raw_t := entry.get("target"), list):
        fb = sval(entry, "realization_rationale")
        for ti, tgt in enumerate(raw_t):
            if isinstance(tgt, Mapping) and not (sval(tgt, "rationale") or fb):
                fld = f"target[{ti}].rationale"
                bag.add("missing_rationale", f"target[{ti}] requires rationale", fld, index)
    if isinstance(adm := entry.get("admission"), Mapping):
        rc, fld = adm.get("criteria"), "admission.criteria"
        if rc is not None and not isinstance(rc, list):
            kw = {"exp": "list", "obs": type(rc).__name__}
            bag.add("invalid_admission_criteria", f"{fld} must be a list", fld, index, **kw)
        elif (
            new_rule
            and not entry.get("proofs")
            and isinstance(rc, list)
            and "guarded_by_test" in rc
        ):
            msg = (
                "admission.criteria includes 'guarded_by_test' without proofs[]; "
                "add a proof or omit 'guarded_by_test'"
            )
            bag.add("guarded_by_test_requires_proof", msg, fld, index)
    doc, shape_probs = ar_handoff.read_handoff_shapes(
        {"entries": [dict(entry)], "records": [], "history": []}
    )
    bag.extend([p.to_validation_problem() for p in shape_probs])
    if doc.entries:
        _, _, _, issues = read_entry_keep_and_scope(entry, doc.entries[0], f"entries[{index}]")
        for _, msg in issues:
            bag.add("entry_keep_scope_invalid", msg, "keep", index)
    return bag.items


def validate_stands_on_patch_problems(
    rec: Mapping[str, Any], existing_descriptors: Sequence[Mapping[str, Any]], *, dep_id: str
) -> list[ValidationProblem]:
    fields = as_map(rec.get("fields"))
    if "stands_on_patch" not in fields:
        return []
    bag, loc_fn = ProblemBag(dep_id, "records"), ar_handoff.read_locator
    for _, msg, fld, exp, obs in _sop.stands_on_patch_problems(
        rec, "dependent", dep_id, dep_id, loc_fn
    ):
        bag.add("invalid_stands_on_patch", msg, fld, exp=exp, obs=obs)
    if not isinstance(patch := fields.get("stands_on_patch"), Mapping):
        return bag.items
    ex_keys = {
        p.exact_key
        for d in existing_descriptors
        for p, e in (_sop.parse_patch_target(d, loc_fn),)
        if e is None and p
    }
    checks = (
        ("add", False, "duplicate_stands_on_add", "already exists"),
        ("remove", True, "missing_stands_on_remove", "not in existing stands_on"),
        ("update", True, "missing_stands_on_update_old", "old not in existing stands_on"),
    )
    for key, must_ex, code, msg in checks:
        for item in patch.get(key) or ():
            raw = item.get("old") if key == "update" and isinstance(item, Mapping) else item
            parsed, err = _sop.parse_patch_target(raw, loc_fn)
            if err is None and parsed is not None:
                miss = bool(ex_keys) and parsed.exact_key not in ex_keys
                if miss if must_ex else (parsed.exact_key in ex_keys):
                    bag.add(code, f"stands_on_patch.{key} {msg}", f"fields.stands_on_patch.{key}")
    return bag.items


def format_validation_problems(problems: Sequence[ValidationProblem]) -> str:
    out: list[str] = []
    for p in problems:
        idx = f"[{p.where_index}]" if p.where_index is not None else ""
        fld = f".{p.where_field}" if p.where_field else ""
        t, e, o = p.target_id, p.expected_kind, p.observed_kind
        meta = [f"{k}={v}" for k, v in (("target", t), ("expected", e), ("observed", o)) if v]
        out.append(" | ".join([f"[{p.code}] {p.where_section}{idx}{fld}", *meta, p.message]))
    return "\n".join(out)


_PATCH_HIST_KEYS: Final[frozenset[str]] = frozenset(
    {"disposition", "effect", "reason", "covers", "examined", "because", "subject"}
)


def _check_patch_rec(i: int, rec: Row, defined: set[str]) -> list[str]:
    errs: list[str] = []
    if bad := sorted(set(rec) & _PATCH_HIST_KEYS):
        errs.append(f"upsert_records[{i}] has history keys {bad}")
    if extra := sorted(set(rec) - HANDOFF_RECORD_KEYS):
        errs.append(f"upsert_records[{i}] unknown keys {extra}")
    if (rk := sval(rec, "kind")) and rk not in STAGE2_ALLOWED_RECORD_KINDS:
        errs.append(f"upsert_records[{i}] invalid kind={rk!r}")
    f = as_map(rec.get("fields"))
    if bad_f := sorted(set(f) & _PATCH_HIST_KEYS):
        errs.append(f"upsert_records[{i}].fields has history keys {bad_f}")
    if "title" in f:
        tp = validate_title_problem(
            f, new_rule=False, section="records", index=i, target_id=sval(rec, "id")
        )
        if tp:
            errs.append(format_validation_problems([tp]))
    for m in f.get("members") or ():
        if isinstance(m, str) and m.startswith("handoff:") and m[8:] not in defined:
            errs.append(f"upsert_records[{i}] undefined handle {m!r}")
    return errs


def _check_patch_lists(patch: Mapping[str, Any]) -> list[str]:
    obj_k = (
        "upsert_entries",
        "upsert_records",
        "upsert_history",
        "request_fresh_rejudgment_subjects",
    )
    str_k = ("remove_entry_ids", "remove_record_keys", "remove_history_subjects")
    return [
        f"{k} must be a list of {label}"
        for keys, typ, label in ((obj_k, Mapping, "objects"), (str_k, str, "strings"))
        for k in keys
        if (raw := patch.get(k)) is not None
        and (not isinstance(raw, list) or any(not isinstance(x, typ) for x in raw))
    ]


def collect_owned_entry_ids(
    bundle: Mapping[str, Any] | None, draft: HandoffDraft | None
) -> dict[str, frozenset[str]]:
    by_s: dict[str, set[str]] = {}

    def _add(subj: str, rows: Any) -> None:
        if subj:
            by_s.setdefault(subj, set()).update(
                k for e in as_maps(rows) if (k := sval(e, "id") or sval(e, "entryId"))
            )

    if bundle:
        for li in as_maps(bundle.get("linkedItems")):
            _add(sval(li, "invariantId"), li.get("anchors"))
        for wl in as_maps(as_map(bundle.get("obligations")).get("worklistItems")):
            if (iid := sval(wl, "subject")).startswith("INV-"):
                f = as_map(wl.get("facts"))
                _add(iid, f.get("entries") or f.get("covers"))
    for h in draft.history if draft is not None else ():
        _add(sval(h, "subject"), h.get("covers"))
    return {k: frozenset(v) for k, v in by_s.items()}


def _check_patch_owner_conflicts(
    entries: Sequence[Row], records: Sequence[Row], draft: HandoffDraft | None
) -> list[str]:
    if draft is None:
        return []
    ex_e = {k: _entry_owner(e) for e in draft.entries if (k := sval(e, "id"))}
    ex_r = {k: _record_owner(r) for r in draft.records if (k := sval(r, "key") or sval(r, "id"))}
    tag, errs = "[handle_owner_conflict]", list[str]()
    for i, e in enumerate(entries):
        if (eid := sval(e, "id")) and (eid in ex_e or eid in ex_r):
            if eid in ex_e and ex_e[eid] != _entry_owner(e):
                errs.append(f"{tag} upsert_entries[{i}] id {eid!r} owned by {ex_e[eid][1]!r}")
            elif eid in ex_r:
                errs.append(f"{tag} upsert_entries[{i}] id {eid!r} collides with record")
    for i, r in enumerate(records):
        if not sval(r, "id") and (rk := sval(r, "key")) and (rk in ex_r or rk in ex_e):
            if rk in ex_r and ex_r[rk] != _record_owner(r):
                errs.append(f"{tag} upsert_records[{i}] key {rk!r} owned by {ex_r[rk][1]!r}")
            elif rk in ex_e:
                errs.append(f"{tag} upsert_records[{i}] key {rk!r} collides with entry")
    return errs


def _check_patch_history_row(
    i: int, r: Row, ent_src: Sequence[Row], owned_map: Mapping[str, frozenset[str]]
) -> list[str]:
    errs: list[str] = []
    s, d = sval(r, "subject"), sval(r, "disposition")
    if s.startswith(("hunk:", "file:")) and d and d != "no_invariant":
        errs.append(f"upsert_history[{i}] ({s}) requires no_invariant, got {d!r}")
    if probs := validate_because_problems(r, subject=s, index=i):
        errs.append(format_validation_problems(probs))
    if (raw_cov := r.get("covers")) is not None and raw_cov != []:
        vh = owned_handoff_handles_for_subject(s, ent_src, require_sidecar=True)
        kw = {"owned_entry_ids": owned_map.get(s, frozenset()), "owned_handoff_handles": vh}
        if cprobs := validate_covers_ownership(raw_cov, subject=s, **kw, disposition=d):
            errs.append(format_validation_problems(cprobs))
    return errs


def validate_patch_pre(
    patch: Mapping[str, Any],
    draft: HandoffDraft | None = None,
    *,
    normalize_history: Callable[[Mapping[str, Any]], Row] | None = None,
    owned_by_subject: Mapping[str, frozenset[str]] | None = None,
) -> list[str]:
    if shape_errs := _check_patch_lists(patch):
        return shape_errs
    entries = as_maps(patch.get("upsert_entries"))
    records, rows = as_maps(patch.get("upsert_records")), as_maps(patch.get("upsert_history"))
    ent_src = (*(draft.entries if draft else ()), *entries)
    defined = {k for e in ent_src if (k := sval(e, "id"))}
    owned_map = (
        owned_by_subject if owned_by_subject is not None else collect_owned_entry_ids(None, draft)
    )
    errs = _check_patch_owner_conflicts(entries, records, draft)
    for i, e in enumerate(entries):
        subj, nr = sval(e, "invariant_id") or sval(e, "id"), not e.get("invariant_id")
        if probs := validate_entry_problems(e, subject=subj, new_rule=nr, index=i):
            errs.append(format_validation_problems(probs))
    for i, r in enumerate(records):
        errs.extend(_check_patch_rec(i, r, defined))
    for i, r in enumerate(rows):
        errs.extend(_check_patch_history_row(i, r, ent_src, owned_map))
    if not errs and (entries or records or rows):
        norm_h = [normalize_history(r) for r in rows] if normalize_history else rows
        if probs := validate_handoff_payload_problems(entries, records, norm_h):
            errs.append(format_validation_problems(probs))
    return errs
