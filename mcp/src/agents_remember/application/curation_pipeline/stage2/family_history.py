"""Stage 2B family open-history preservation and changed-row validation helpers (0 regexes, 0 writes)."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any

from agents_remember.memory_quality.knowledge_validator.family_routes import route_covers
from agents_remember.models.knowledge.effect import ADMITTED_EFFECT_LABELS
from agents_remember.models.knowledge_files import history as _hist
from agents_remember.models.knowledge_files.canonical import CanonicalFormatError
from agents_remember.models.knowledge_files.documents import (
    owner_history_attempt,
    parse_history_document,
)

from .. import draft as _d
from . import dtos as _dtos

_EFFECT_SET = frozenset(ADMITTED_EFFECT_LABELS)


def stored_family_member_ids(fam: Mapping[str, Any]) -> list[str]:
    """Extract distinct ``INV-*`` member IDs from a family record, catalog entry, or worklist mapping."""
    raw = [
        *(fam.get("members") or ()),
        *(fam.get("baseMembers") or ()),
        *(_d.as_map(fam.get("facts")).get("members") or ()),
    ]
    out = [
        v
        for m in raw
        if (v := (_d.sval(m, "id") if isinstance(m, Mapping) else str(m).strip())).startswith(
            "INV-"
        )
    ]
    return list(dict.fromkeys(out))


def base_family_member_ids(fam: Mapping[str, Any]) -> tuple[bool, list[str]]:
    """Return ``(known, base_member_ids)`` from a ``familyCatalog`` entry (never worklist revs)."""
    if "baseMembers" in fam:
        return True, stored_family_member_ids({"members": fam.get("baseMembers") or ()})
    raw_members = fam.get("members")
    if (
        isinstance(raw_members, Sequence)
        and not isinstance(raw_members, (str, bytes))
        and not any(isinstance(m, Mapping) for m in raw_members)
    ):
        return True, stored_family_member_ids({"members": raw_members})
    return False, []


def proposed_family_member_replacement(
    tid: str, recs: Sequence[Mapping[str, Any]]
) -> tuple[bool, list[str]]:
    """Return ``(has_replacement, proposed_members)`` when ``recs`` replaces ``fields.members``."""
    has_replacement = False
    proposed: list[str] = []
    for r in recs:
        if _d.sval(r, "id") != tid or _d.sval(r, "kind") not in ("", "family"):
            continue
        fields = _d.as_map(r.get("fields"))
        if "members" in fields and isinstance(fields.get("members"), (list, tuple)):
            has_replacement = True
            proposed = stored_family_member_ids({"members": fields.get("members") or ()})
    return has_replacement, proposed


def expected_family_examined_members(
    item: Mapping[str, Any], tid: str, recs: Sequence[Mapping[str, Any]]
) -> list[str]:
    """Compute required ``examined`` member IDs: ``base U proposed`` on replacement, else ``K_B U K_C``."""
    has_repl, proposed = proposed_family_member_replacement(tid, recs)
    if has_repl:
        if "base_members" in item:
            base = [str(m).strip() for m in (item.get("base_members") or ()) if str(m).strip()]
        else:
            has_b, b_ids = base_family_member_ids(
                _d.as_map(item.get("family")) or _d.as_map(item.get("facts"))
            )
            base = b_ids if has_b else list(item.get("required_members") or ())
        return list(dict.fromkeys([*base, *proposed]))
    req = list(
        item.get("required_members") or stored_family_member_ids(_d.as_map(item.get("family")))
    )
    return list(dict.fromkeys([*req, *proposed]))


def merge_family_entry(
    by_id: dict[str, _d.Row],
    head: tuple[str, str],
    req_members: list[str],
    facts: Mapping[str, Any],
    *,
    base_members: Sequence[str] | None = None,
) -> None:
    """Merge family worklist/catalog membership and route-condition facts by family ID."""
    fid, kind = head
    if fid not in by_id:
        row: _d.Row = {
            "id": fid,
            "kind": kind,
            "required_members": list(dict.fromkeys(req_members)),
            "facts": dict(facts),
        }
        if base_members is not None:
            row["base_members"] = list(dict.fromkeys(base_members))
        by_id[fid] = row
        return
    ex = by_id[fid]
    ex["required_members"] = list(dict.fromkeys([*ex.get("required_members", ()), *req_members]))
    if base_members is not None and "base_members" not in ex:
        ex["base_members"] = list(dict.fromkeys(base_members))
    if kind == "family_route_condition":
        conds = list(ex.get("route_conditions") or ())
        conds.append(dict(facts))
        ex["route_conditions"] = conds
    else:
        ex["facts"] = {**dict(facts), **dict(_d.as_map(ex.get("facts")))}


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def bundle_guarantee_changed_families(bundle: Mapping[str, Any]) -> frozenset[str]:
    """Return ``FAM-*`` IDs flagged ``guarantee-changed`` in ``familyCatalog`` or worklist items."""
    found = {
        fid
        for fam in _d.catalog_items(bundle.get("familyCatalog"))
        if (fid := _d.sval(fam, "id")).startswith("FAM-")
        and "guarantee-changed" in (fam.get("reachedBy") or ())
    }
    for w in _d.as_maps(_d.as_map(bundle.get("obligations")).get("worklistItems")):
        if (
            w.get("kind") == "reached_family"
            and (fid := _d.sval(w, "subject")).startswith("FAM-")
            and "guarantee-changed" in (_d.as_map(w.get("facts")).get("reachedBy") or ())
        ):
            found.add(fid)
    return frozenset(found)


def _read_leaf_history_files(
    memory_root: Path, leaf_id: str
) -> list[tuple[int, _hist.HistoryFile]]:
    hdir = memory_root / "knowledge" / "history"
    if not leaf_id or not hdir.is_dir():
        return []
    parsed: list[tuple[int, _hist.HistoryFile]] = []
    for path in sorted(hdir.glob("*.json")):
        rel = f"knowledge/history/{path.name}"
        if owner_history_attempt(rel, leaf_id) is None:
            continue
        try:
            history = parse_history_document(rel, path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, CanonicalFormatError, ValueError):
            continue
        if history.owner_kind == "leaf" and history.owner_id == leaf_id:
            parsed.append((history.attempt_number, history))
    return sorted(parsed, key=lambda pair: pair[0])


def _fold_prior_changed_rows(
    prior: dict[str, _d.Row],
    history: _hist.HistoryFile,
    guarantee_changed_fids: frozenset[str],
) -> None:
    for row in history.rows:
        if not isinstance(row, _hist.FamilyRow):
            continue
        if history.closed and row.subject not in guarantee_changed_fids:
            continue
        if row.disposition == "changed":
            prior[row.subject] = {
                "disposition": "changed",
                "effect": row.effect,
                "revision": row.revision,
                "examined": [m.id for m in row.examined],
                "_examined_revisions": {m.id: m.revision for m in row.examined},
            }
        else:
            prior.pop(row.subject, None)


def load_prior_leaf_changed_families(
    memory_root: Path,
    leaf_id: str,
    *,
    guarantee_changed_fids: frozenset[str] = frozenset(),
) -> dict[str, _d.Row]:
    """Read unlanded governing ``changed`` family rows for ``leaf_id`` from scratch ``memory_root``."""
    prior: dict[str, _d.Row] = {}
    for _, history in _read_leaf_history_files(memory_root, leaf_id):
        _fold_prior_changed_rows(prior, history, guarantee_changed_fids)
    return prior


def public_prior_family_row(row: Mapping[str, Any]) -> _d.Row:
    """Strip internal underscore-prefixed metadata before exposing a prior family row to prompts."""
    return {k: v for k, v in row.items() if not k.startswith("_")}


def _is_unchanged_family_restatement(item: Mapping[str, Any], prior: Mapping[str, Any]) -> bool:
    if _d.sval(prior, "disposition") != "changed" or not _d.sval(prior, "effect"):
        return False
    prev = prior.get("revision")
    fam_rev = _d.as_map(item.get("family")).get("revision")
    srev = (
        item.get("stored_revision")
        if item.get("stored_revision") is not None
        else (fam_rev if fam_rev is not None else _d.as_map(item.get("facts")).get("revision"))
    )
    if not (_is_int(prev) and _is_int(srev) and srev == prev):
        return False
    req_m = set(
        item.get("required_members") or stored_family_member_ids(_d.as_map(item.get("family")))
    )
    prior_ex = {str(x).strip() for x in (prior.get("examined") or ()) if str(x).strip()}
    return (not prior_ex and not req_m) or (prior_ex == req_m)


def check_changed_family_record(
    bag: _dtos.ProblemBag,
    item: Mapping[str, Any],
    tid: str,
    hrow: Mapping[str, Any] | None,
    recs: Sequence[_d.Row],
) -> None:
    """Require a ``FAM-*`` record on ``changed`` unless restating an unchanged prior ``changed`` row."""
    if any(_d.sval(r, "id") == tid and _d.sval(r, "kind") in ("", "family") for r in recs):
        return
    prior = _d.as_map(item.get("prior_leaf_changed_row"))
    if not recs and _is_unchanged_family_restatement(item, prior):
        peff = _d.sval(prior, "effect")
        reff = _d.sval(hrow, "effect") if hrow is not None else ""
        if peff and reff and reff != peff:
            bag.add(
                "prior_changed_family_effect_mismatch",
                f"history-only restatement of {tid} without records[] must carry original "
                f"effect={peff!r}, got {reff!r} (or include an updated FAM-* record in records[])",
                "effect",
            )
        elif not reff or reff not in _EFFECT_SET:
            bag.add(
                "missing_effect",
                f"changed family row for {tid} requires effect={peff or '<effect>'!r}",
                "effect",
            )
        return
    bag.add(
        "changed_family_requires_record",
        f"disposition='changed' on {tid} requires a matching family record in records[] "
        f"({{'id':'{tid}','key':'{tid}','kind':'family','fields':{{'guarantee':'...'}},'keep':[...]}}) "
        "or use disposition='no_impact' with records:[]",
        sec="records",
    )


_FAMILY_KEEP_NON_ROUTES = ("title", "guarantee", "members", "admission")


def _stored_member_ids(base: Mapping[str, Any] | None) -> list[str]:
    if not base:
        return []
    raw = [*(base.get("members") or ()), *(_d.as_map(base.get("facts")).get("members") or ())]
    return [
        v
        for m in raw
        if (v := (_d.sval(m, "id") if isinstance(m, Mapping) else str(m).strip())).startswith(
            "INV-"
        )
    ]


def _add_uncovered_routes(
    rec: _d.Row, member_paths: Mapping[str, set[str]], mem: Path
) -> tuple[str, list[str], _d.Row | None, list[str]]:
    fid = _d.sval(rec, "id")
    flds = dict(rec["fields"]) if isinstance(rec.get("fields"), dict) else {}
    base = _d.load_stored_record(mem, fid) if fid else None
    all_members = list(
        dict.fromkeys(
            [
                *(m for m in (flds.get("members") or ()) if isinstance(m, str)),
                *_stored_member_ids(base),
            ]
        )
    )
    need = {p for m in all_members for p in member_paths.get(m, ())}
    if not need:
        return fid, [], base, all_members
    routes = list(flds.get("routes") or (_d.as_map(base).get("routes") or ()))
    unc = [f for f in sorted(need) if not any(route_covers(r, f) for r in routes)]
    for f in unc:
        par = PurePosixPath(f).parent.as_posix()
        if (rt := "." if par in ("", ".") else par) not in routes:
            routes.append(rt)
    if unc:
        flds["routes"], rec["fields"] = routes, flds
        if isinstance(keep := rec.get("keep"), list):
            kept = [k for k in keep if k != "routes"]
            rec.pop("keep", None)
            if kept:
                rec["keep"] = kept
    return fid, unc, base, all_members


def _collect_member_path_entries(
    draft: _d.HandoffDraft,
) -> tuple[dict[str, set[str]], dict[tuple[str, str], list[str]]]:
    member_paths: dict[str, set[str]] = {}
    path_entries: dict[tuple[str, str], list[str]] = {}
    for e in draft.entries:
        paths = {p for t in _d.as_maps(e.get("target")) if (p := _d.sval(t, "path"))}
        if not paths and (top_p := _d.sval(e, "path")):
            paths = {top_p}
        if not paths:
            continue
        eid = _d.sval(e, "id")
        keys: list[str] = []
        if eid:
            keys.append(f"handoff:{eid}")
        if (iid := _d.sval(e, "invariant_id")).startswith("INV-"):
            keys.append(iid)
        for key in keys:
            member_paths.setdefault(key, set()).update(paths)
            if eid:
                for p in paths:
                    lst = path_entries.setdefault((key, p), [])
                    if eid not in lst:
                        lst.append(eid)
    return member_paths, path_entries


def _trigger_ids_for_uncovered(
    members: Sequence[str],
    unc: Sequence[str],
    path_entries: Mapping[tuple[str, str], Sequence[str]],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    eids, mems = list[str](), list[str]()
    for m in members:
        matched = False
        for p in unc:
            for eid in path_entries.get((m, p), ()):
                matched = True
                if eid not in eids:
                    eids.append(eid)
        if matched and m not in mems:
            mems.append(m)
    return tuple(eids), tuple(mems)


def _norm_examined_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(v) for x in raw if (v := x.get("id") if isinstance(x, Mapping) else x)]


def _normalize_family_examined(draft: _d.HandoffDraft) -> None:
    for row in draft.history:
        if _d.sval(row, "subject").startswith("FAM-") and isinstance(
            ex := row.get("examined"), list
        ):
            row["examined"] = _norm_examined_list(ex)


def _record_synthesized_family_prov(
    fid: str,
    provenance: _d.ProvenanceLedger | None,
    *,
    kind: str = "record",
    trigger_entry_ids: Sequence[str] = (),
    trigger_members: Sequence[str] = (),
) -> None:
    if provenance is None or not fid:
        return
    trig_e = set(trigger_entry_ids)
    matches = (
        [i for i in provenance.items if i.item_kind == "entry" and i.item_key in trig_e]
        if trig_e
        else []
    )
    if not matches and trigger_members:
        trig_m = set(trigger_members)
        matches = [i for i in provenance.items if i.item_kind == "history" and i.item_key in trig_m]
    existing_idx = next(
        (
            idx
            for idx in range(len(provenance.items) - 1, -1, -1)
            if provenance.items[idx].item_kind == kind and provenance.items[idx].item_key == fid
        ),
        None,
    )
    if existing_idx is not None:
        cur = provenance.items[existing_idx]
        extra = [
            m.source_call_id
            for m in matches
            if m.source_call_id and m.source_call_id != cur.source_call_id
        ]
        if extra:
            merged = tuple(dict.fromkeys([*cur.parent_call_ids, *extra]))
            if merged != cur.parent_call_ids:
                provenance.items[existing_idx] = replace(cur, parent_call_ids=merged)
        return
    other = "history" if kind == "record" else "record"
    src = next(
        (i for i in reversed(provenance.items) if i.item_kind == other and i.item_key == fid),
        None,
    )
    if src is None:
        if not matches:
            return
        src = matches[-1]
    extra = [
        m.source_call_id
        for m in matches
        if m.source_call_id and m.source_call_id != src.source_call_id
    ]
    parents = tuple(dict.fromkeys([*src.parent_call_ids, *extra]))
    args = (src.source_call_id, src.phase, src.prompt_sha256, src.model_reasoning)
    provenance.record(_d.ProvenanceItem(kind, fid, *args, parents))


def _apply_stored_family_routes(
    draft: _d.HandoffDraft,
    member_index: tuple[Mapping[str, set[str]], Mapping[tuple[str, str], Sequence[str]]],
    memory_root: Path,
    handled_fids: set[str],
    provenance: _d.ProvenanceLedger | None,
) -> list[tuple[str, list[str], _d.Row | None, tuple[str, ...], tuple[str, ...]]]:
    member_paths, entry_map = member_index
    fdir = memory_root / "knowledge" / "families"
    if not fdir.is_dir() or not member_paths:
        return []
    added: list[tuple[str, list[str], _d.Row | None, tuple[str, ...], tuple[str, ...]]] = []
    for p in sorted(fdir.glob("FAM-*.json")):
        base = _d.read_json_dict(p)
        fid = _d.sval(base, "id")
        if (
            not fid
            or fid in handled_fids
            or "retired" in (_d.sval(base, "status").lower(), _d.sval(base, "state").lower())
        ):
            continue
        stored_m = _stored_member_ids(base)
        need = {fp for m in stored_m for fp in member_paths.get(m, ())}
        if not need:
            continue
        routes = list(base.get("routes") or ())
        unc = [f for f in sorted(need) if not any(route_covers(r, f) for r in routes)]
        if not unc:
            continue
        for f in unc:
            par = PurePosixPath(f).parent.as_posix()
            if (rt := "." if par in ("", ".") else par) not in routes:
                routes.append(rt)
        keep = [k for k in _FAMILY_KEEP_NON_ROUTES if base.get(k) is not None]
        rec: _d.Row = {"kind": "family", "id": fid, "key": fid, "fields": {"routes": routes}}
        if keep:
            rec["keep"] = keep
        draft.upsert_record(rec)
        trig_e, trig_m = _trigger_ids_for_uncovered(stored_m, unc, entry_map)
        _record_synthesized_family_prov(
            fid, provenance, kind="record", trigger_entry_ids=trig_e, trigger_members=trig_m
        )
        added.append((fid, unc, base, trig_e, trig_m))
    return added


@dataclass(frozen=True, slots=True)
class _FlipHistoryCtx:
    base: Mapping[str, Any] | None = None
    provenance: _d.ProvenanceLedger | None = None
    known_history: Sequence[Mapping[str, Any]] = ()
    trigger_entry_ids: Sequence[str] = ()
    trigger_members: Sequence[str] = ()


def _draft_family_member_ids(draft: _d.HandoffDraft, fid: str) -> list[str]:
    members: list[str] = []
    for rec in draft.records:
        if _d.sval(rec, "kind") != "family" or _d.sval(rec, "id") != fid:
            continue
        flds = _d.as_map(rec.get("fields"))
        for m in flds.get("members") or ():
            if (
                isinstance(m, str)
                and (cleaned := m.strip()).startswith("INV-")
                and cleaned not in members
            ):
                members.append(cleaned)
    return members


def _reroute_row_in_place(row: _d.Row, required_members: list[str]) -> None:
    if isinstance(row.get("examined"), list):
        row["examined"] = _norm_examined_list(row["examined"])
    disp = _d.sval(row, "disposition")
    if disp == "no_impact":
        row["disposition"] = "rerouted"
        row.pop("effect", None)
        disp = "rerouted"
    if disp == "rerouted":
        existing = row["examined"] if isinstance(row.get("examined"), list) else []
        row["examined"] = list(dict.fromkeys([*existing, *required_members]))


def _flip_family_history(
    draft: _d.HandoffDraft,
    fid: str,
    unc: list[str],
    ctx: _FlipHistoryCtx = _FlipHistoryCtx(),
) -> None:
    if not fid:
        return
    stored_members = _stored_member_ids(ctx.base)
    draft_members = _draft_family_member_ids(draft, fid)
    known = next((h for h in ctx.known_history if _d.sval(h, "subject") == fid), None)
    known_ex = _norm_examined_list(known.get("examined")) if known is not None else []
    required_members = list(dict.fromkeys([*known_ex, *stored_members, *draft_members]))
    found = False
    for row in draft.history:
        if _d.sval(row, "subject") == fid:
            found = True
            _reroute_row_in_place(row, required_members)
    if not found:
        if known is not None:
            row = copy.deepcopy(dict(known))
            _reroute_row_in_place(row, required_members)
        else:
            row = {
                "subject": fid,
                "disposition": "rerouted",
                "examined": required_members,
                "reason": f"Extended family routes for member paths: {', '.join(unc)}",
            }
        draft.upsert_history(row)
    _record_synthesized_family_prov(
        fid,
        ctx.provenance,
        kind="history",
        trigger_entry_ids=ctx.trigger_entry_ids,
        trigger_members=ctx.trigger_members,
    )


def sync_family_member_routes(
    draft: _d.HandoffDraft,
    *,
    memory_root: Path,
    provenance: _d.ProvenanceLedger | None = None,
    allow_disposition_flip: bool = True,
    known_history: Sequence[Mapping[str, Any]] = (),
) -> list[_d.Row]:
    member_paths, path_entries = _collect_member_path_entries(draft)
    _normalize_family_examined(draft)
    changes: list[_d.Row] = []
    handled: set[str] = set()
    updates: list[tuple[str, list[str], _d.Row | None, tuple[str, ...], tuple[str, ...]]] = []
    for rec in draft.records:
        if _d.sval(rec, "kind") != "family":
            continue
        fid, unc, base, all_m = _add_uncovered_routes(rec, member_paths, memory_root)
        if fid:
            handled.add(fid)
        if unc:
            trig_e, trig_m = _trigger_ids_for_uncovered(all_m, unc, path_entries)
            _record_synthesized_family_prov(
                fid, provenance, kind="record", trigger_entry_ids=trig_e, trigger_members=trig_m
            )
            updates.append((fid, unc, base, trig_e, trig_m))
    updates.extend(
        _apply_stored_family_routes(
            draft, (member_paths, path_entries), memory_root, handled, provenance
        )
    )
    for fid, unc, base, trig_e, trig_m in updates:
        changes.append({"kind": "sync_family_routes", "family": fid, "added_routes": unc})
        if provenance is not None:
            provenance.deterministic_alignments.append(changes[-1])
        if allow_disposition_flip:
            base_doc = base if base is not None else _d.load_stored_record(memory_root, fid)
            _flip_family_history(
                draft,
                fid,
                unc,
                _FlipHistoryCtx(base_doc, provenance, known_history, trig_e, trig_m),
            )
    return changes
