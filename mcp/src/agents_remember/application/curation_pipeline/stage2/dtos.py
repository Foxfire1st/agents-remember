"""Stage 2/3 typed identifier DTOs, opaque local handle allocator, and AR decoder validation."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any, Final

from pydantic import Field, TypeAdapter, ValidationError

from agents_remember.application.knowledge_writer import handoff as ar_handoff
from agents_remember.application.knowledge_writer import stands_on_patch as _sop
from agents_remember.application.knowledge_writer.record_keep import read_entry_keep_and_scope
from agents_remember.application.knowledge_writer.rule_titles import read_title
from agents_remember.models.curation_pipeline.contracts import ValidationProblem, ValidationSection
from agents_remember.models.knowledge_files.history import Because
from agents_remember.models.knowledge_files.ids import RECORD_PREFIXES

from .. import bundle_gate as _bg
from ..draft import HANDOFF_RECORD_KEYS, HandoffDraft, Row, as_map, as_maps, sval
from .dependent_removal import (
    DependentRemovalBounds,
    dependent_handoff_handles,
    effective_dependent_handoff_aliases,
    has_spoofed_remove,
    is_ambiguous_unreadable_handoff_subject,
    is_canonical_dependent_removal,
    is_dependent_subject,
    normalize_dependent_subject,
)
from .handles import (
    EvidenceRef,
    LocalHandleAllocator,
    ProposalRef,
    StoredId,
    _entry_owner,
    _record_owner,
    entry_owners_compatible,
    owned_handoff_handles_for_subject,
)

__all__ = [
    "STAGE2_ALLOWED_RECORD_KINDS",
    "EvidenceRef",
    "LocalHandleAllocator",
    "ProblemBag",
    "ProposalRef",
    "StoredId",
    "collect_owned_entry_ids",
    "format_validation_problems",
    "owned_handoff_handles_for_subject",
    "validate_because_problems",
    "validate_covers_ownership",
    "validate_entry_problems",
    "validate_handoff_payload_problems",
    "validate_patch_pre",
    "validate_stands_on_patch_problems",
    "validate_title_problem",
]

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


def _cover_hint(owned_ids: frozenset[str], owned_ho: frozenset[str]) -> str:
    return (
        f"allowed owned_entry_ids={sorted(owned_ids)}; "
        f"existing_handoff_handles={sorted(owned_ho)} "
        '(local draft entries MUST use {"handoff":"<handle>"}, never {"id":"<handle>"})'
    )


def _check_one_cover(
    bag: ProblemBag, i: int, cov: Any, ctx: tuple[frozenset[str], frozenset[str], str]
) -> None:
    owned_ids, owned_ho, disp = ctx
    if isinstance(cov, str):
        if (bad := cov.strip()) not in owned_ids:
            msg = f"covers[{i}] {bad[:80]!r} not owned by {bag.target}; {_cover_hint(owned_ids, owned_ho)}"
            bag.add("foreign_cover_id", msg, "covers", i)
    elif not isinstance(cov, Mapping):
        bag.add(
            "invalid_cover_shape",
            f"covers[{i}] must be str/obj",
            "covers",
            i,
            obs=type(cov).__name__,
        )
    elif ("id" in cov) == ("handoff" in cov):
        bag.add("invalid_cover_discriminator", f"covers[{i}] needs id or handoff", "covers", i)
    elif "id" in cov:
        if (bad := sval(cov, "id")) not in owned_ids:
            msg = f"covers[{i}].id {bad[:80]!r} not owned by {bag.target}; {_cover_hint(owned_ids, owned_ho)}"
            bag.add("foreign_cover_id", msg, "covers", i)
        elif cov.get("remove") is True and disp in ("moved", "no_impact"):
            bag.add(
                "invalid_cover_remove", f"covers[{i}] forbids remove=true on {disp!r}", "covers", i
            )
    elif disp in ("moved", "no_impact"):
        bag.add("dangling_handoff_cover", f"covers[{i}] forbids handoff on {disp!r}", "covers", i)
    elif (bad := sval(cov, "handoff")) not in owned_ho:
        msg = f"covers[{i}].handoff {bad[:80]!r} not in entries for {bag.target}; {_cover_hint(owned_ids, owned_ho)}"
        bag.add("unknown_handoff_cover", msg, "covers", i)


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


def _check_patch_rec_remove(
    i: int,
    rec: Row,
    rk: str,
    auth_rem: frozenset[str],
    aliases: Mapping[str, str] | None = None,
) -> list[str]:
    errs: list[str] = []
    rid = normalize_dependent_subject(sval(rec, "id") or sval(rec, "key"), aliases)
    if "remove" in rec:
        if rk != "dependent":
            errs.append(
                f"[unauthorized_record_remove] upsert_records[{i}] 'remove' is only valid for "
                f"verified deleted DPD-* dependents, not kind={rk!r}"
            )
        elif rec.get("remove") is not True or rid not in auth_rem:
            errs.append(
                f"[spoofed_dependent_remove] upsert_records[{i}] cannot remove {rid!r}: "
                "document is not verified deleted"
            )
        elif not is_canonical_dependent_removal(rec, rid):
            errs.append(
                f"[invalid_dependent_remove_shape] upsert_records[{i}] dependent removal "
                f"requires canonical id={rid!r}, key={rid!r}, remove:true, fields={{}} and no keep"
            )
    elif (rk == "dependent" or rid.startswith("DPD-")) and rid in auth_rem:
        errs.append(
            f"[deleted_dependent_requires_removal] upsert_records[{i}] cannot confirm/upsert "
            f"verified-deleted {rid!r}; emit canonical remove:true with fields={{}}"
        )
    if rk == "dependent" and "remove" in as_map(rec.get("fields")):
        errs.append(f"[spoofed_dependent_remove] upsert_records[{i}].fields forbids 'remove'")
    return errs


def _check_patch_rec(
    i: int,
    rec: Row,
    defined: set[str],
    auth_rem: frozenset[str] = frozenset(),
    aliases: Mapping[str, str] | None = None,
) -> list[str]:
    errs: list[str] = []
    if bad := sorted(set(rec) & _PATCH_HIST_KEYS):
        errs.append(f"upsert_records[{i}] has history keys {bad}")
    if extra := sorted(set(rec) - HANDOFF_RECORD_KEYS):
        errs.append(f"upsert_records[{i}] unknown keys {extra}")
    if (rk := sval(rec, "kind")) and rk not in STAGE2_ALLOWED_RECORD_KINDS:
        errs.append(f"upsert_records[{i}] invalid kind={rk!r}")
    errs.extend(_check_patch_rec_remove(i, rec, rk, auth_rem, aliases))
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
    draft_ids = {k for e in (draft.entries if draft is not None else ()) if (k := sval(e, "id"))}

    def _add(subj: str, rows: Any) -> None:
        if not subj:
            return
        ids = {
            k
            for raw in (rows or ())
            if (
                k := raw.strip()
                if isinstance(raw, str)
                else (sval(raw, "id") or sval(raw, "entryId") if isinstance(raw, Mapping) else "")
            )
            and k not in draft_ids
        }
        if ids:
            by_s.setdefault(subj, set()).update(ids)

    has_bundle = isinstance(bundle, Mapping) and (
        "linkedItems" in bundle or "obligations" in bundle
    )
    if bundle:
        for li in as_maps(bundle.get("linkedItems")):
            iid = sval(li, "invariantId")
            _add(iid, li.get("anchors"))
            _add(iid, _bg.knowledge_change_anchor_ids(li))
        for wl in as_maps(as_map(bundle.get("obligations")).get("worklistItems")):
            if (iid := sval(wl, "subject")).startswith("INV-"):
                f = as_map(wl.get("facts"))
                _add(iid, f.get("entries") or f.get("covers"))
                _add(iid, _bg.knowledge_change_anchor_ids(f))
    if not has_bundle:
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
            if eid in ex_e and not entry_owners_compatible(ex_e[eid], _entry_owner(e)):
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


_EMPTY_DEP_BOUNDS: Final[DependentRemovalBounds] = DependentRemovalBounds()


def _check_patch_history_row(
    i: int,
    r: Row,
    ent_src: Sequence[Row],
    owned_map: Mapping[str, frozenset[str]],
    dep_ctx: tuple[DependentRemovalBounds, tuple[Sequence[Row], ...]] = (_EMPTY_DEP_BOUNDS, ()),
) -> list[str]:
    dep_bounds, rec_groups = dep_ctx
    errs: list[str] = []
    s, d = sval(r, "subject"), sval(r, "disposition")
    is_dep, norm_s = is_dependent_subject(
        s, dep_bounds.handoff_aliases, dep_bounds.dependent_handles
    )
    if s.startswith(("hunk:", "file:")) and d and d != "no_invariant":
        errs.append(f"upsert_history[{i}] ({s}) requires no_invariant, got {d!r}")
    if is_dep and (d == "retired" or sval(r, "effect") == "retire"):
        if d != "retired" or sval(r, "effect") != "retire":
            errs.append(
                f"[mismatched_retired_dependent_row] upsert_history[{i}] ({s}) requires "
                "disposition='retired' and effect='retire'"
            )
        elif norm_s not in dep_bounds.authorized:
            errs.append(
                f"[mismatched_retired_dependent_row] upsert_history[{i}] ({s}) cannot emit "
                "retired row: document is not verified deleted"
            )
        elif norm_s not in dep_bounds.already_removed:
            errs.append(
                f"[mismatched_retired_dependent_row] upsert_history[{i}] ({s}) retired row "
                "requires matching canonical removal record or already-removed candidate DPD-*"
            )
    elif (
        not is_dep
        and (d == "retired" or sval(r, "effect") == "retire")
        and is_ambiguous_unreadable_handoff_subject(s, dep_bounds, *rec_groups)
    ):
        errs.append(
            f"[ambiguous_retired_handoff_subject] upsert_history[{i}] ({s}) cannot verify "
            "dependent alias because dependent alias scan failed"
        )
    if probs := validate_because_problems(r, subject=s, index=i):
        errs.append(format_validation_problems(probs))
    if (raw_cov := r.get("covers")) is not None and raw_cov != []:
        vh = owned_handoff_handles_for_subject(s, ent_src, require_sidecar=True)
        kw = {"owned_entry_ids": owned_map.get(s, frozenset()), "owned_handoff_handles": vh}
        if cprobs := validate_covers_ownership(raw_cov, subject=s, **kw, disposition=d):
            errs.append(format_validation_problems(cprobs))
    return errs


def _rec_tokens(rec: Mapping[str, Any], aliases: Mapping[str, str] | None = None) -> set[str]:
    raw = {t for t in (sval(rec, "key"), sval(rec, "id")) if t}
    return raw | {normalize_dependent_subject(t, aliases) for t in raw}


def _norm_tokens(raw_items: Any, aliases: Mapping[str, str]) -> set[str]:
    return {
        tok
        for raw in (raw_items or ())
        if isinstance(raw, str) and raw.strip()
        for tok in (raw.strip(), normalize_dependent_subject(raw, aliases))
    }


def _check_retained_dep_records(
    kept_draft: Sequence[Row], authorized: frozenset[str], eff_aliases: Mapping[str, str]
) -> list[str]:
    errs: list[str] = []
    for r in kept_draft:
        rid = normalize_dependent_subject(sval(r, "id") or sval(r, "key"), eff_aliases)
        if has_spoofed_remove(r):
            if rid not in authorized or not is_canonical_dependent_removal(r, rid):
                errs.append(
                    f"[spoofed_dependent_remove] retained draft record {rid!r} holds unauthorized remove"
                )
        elif (sval(r, "kind") == "dependent" or rid.startswith("DPD-")) and rid in authorized:
            errs.append(
                f"[deleted_dependent_requires_removal] retained draft record {rid!r} cannot confirm/upsert verified-deleted dependent"
            )
    return errs


def _check_retained_dep_history(
    patch: Mapping[str, Any],
    draft: HandoffDraft | None,
    rows: Sequence[Row],
    post_recs: Sequence[Row],
    eff_bounds: DependentRemovalBounds,
) -> list[str]:
    errs: list[str] = []
    eff_aliases, dep_handles = eff_bounds.handoff_aliases, eff_bounds.dependent_handles
    skip = _norm_tokens(patch.get("remove_history_subjects"), eff_aliases) | {
        tok
        for r in rows
        if (s := sval(r, "subject"))
        for tok in (s, normalize_dependent_subject(s, eff_aliases))
    }
    for h in draft.history if draft else ():
        hs = sval(h, "subject")
        is_dep, ns = is_dependent_subject(hs, eff_aliases, dep_handles)
        if {hs, ns} & skip:
            continue
        is_ret = sval(h, "disposition") == "retired" or sval(h, "effect") == "retire"
        if (
            is_dep
            and is_ret
            and (ns not in eff_bounds.authorized or ns not in eff_bounds.already_removed)
        ):
            errs.append(
                f"[mismatched_retired_dependent_row] retained draft history ({hs}) lacks authorized canonical removal record or prior removal"
            )
        elif (
            not is_dep
            and is_ret
            and is_ambiguous_unreadable_handoff_subject(hs, eff_bounds, post_recs)
        ):
            errs.append(
                f"[ambiguous_retired_handoff_subject] retained draft history ({hs}) cannot verify dependent alias because dependent alias scan failed"
            )
    return errs


def _effective_patch_dep_bounds(
    patch: Mapping[str, Any],
    draft: HandoffDraft | None,
    records: Sequence[Row],
    rows: Sequence[Row],
    base_bounds: DependentRemovalBounds,
) -> tuple[DependentRemovalBounds, list[str], tuple[Row, ...]]:
    seed_aliases = effective_dependent_handoff_aliases(
        base_bounds.handoff_aliases, draft.records if draft else (), records
    )
    drop_r = _norm_tokens(patch.get("remove_record_keys"), seed_aliases)
    over_r = {tok for r in records for tok in _rec_tokens(r, seed_aliases)}
    kept_draft = [
        r
        for r in (draft.records if draft else ())
        if not (_rec_tokens(r, seed_aliases) & (drop_r | over_r))
    ]
    eff_aliases = effective_dependent_handoff_aliases(
        base_bounds.handoff_aliases, kept_draft, records
    )
    dep_handles = dependent_handoff_handles(
        kept_draft, records, base_handles=base_bounds.dependent_handles - drop_r
    )
    errs = _check_retained_dep_records(kept_draft, base_bounds.authorized, eff_aliases)
    post_recs = (*kept_draft, *records)
    removed_dpds = base_bounds.already_removed | frozenset(
        rid
        for r in post_recs
        if sval(r, "kind") == "dependent"
        and r.get("remove") is True
        and (rid := normalize_dependent_subject(sval(r, "id") or sval(r, "key"), eff_aliases))
        in base_bounds.authorized
        and is_canonical_dependent_removal(r, rid)
    )
    eff_bounds = DependentRemovalBounds(
        base_bounds.authorized,
        removed_dpds,
        eff_aliases,
        dep_handles,
        aliases_unreadable=base_bounds.aliases_unreadable,
    )
    errs.extend(_check_retained_dep_history(patch, draft, rows, post_recs, eff_bounds))
    return eff_bounds, errs, post_recs


def validate_patch_pre(
    patch: Mapping[str, Any],
    draft: HandoffDraft | None = None,
    *,
    normalize_history: Callable[[Mapping[str, Any]], Row] | None = None,
    owned_by_subject: Mapping[str, frozenset[str]] | None = None,
    dep_bounds: DependentRemovalBounds | None = None,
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
    base_bounds = dep_bounds if dep_bounds is not None else DependentRemovalBounds()
    eff_bounds, errs, post_recs = _effective_patch_dep_bounds(
        patch, draft, records, rows, base_bounds
    )
    errs.extend(_check_patch_owner_conflicts(entries, records, draft))
    for i, e in enumerate(entries):
        subj, nr = sval(e, "invariant_id") or sval(e, "id"), not e.get("invariant_id")
        if probs := validate_entry_problems(e, subject=subj, new_rule=nr, index=i):
            errs.append(format_validation_problems(probs))
    for i, r in enumerate(records):
        errs.extend(
            _check_patch_rec(i, r, defined, eff_bounds.authorized, eff_bounds.handoff_aliases)
        )
    for i, r in enumerate(rows):
        errs.extend(_check_patch_history_row(i, r, ent_src, owned_map, (eff_bounds, (post_recs,))))
    if not errs and (entries or records or rows):
        norm_h = [normalize_history(r) for r in rows] if normalize_history else rows
        if probs := validate_handoff_payload_problems(entries, records, norm_h):
            errs.append(format_validation_problems(probs))
    return errs
