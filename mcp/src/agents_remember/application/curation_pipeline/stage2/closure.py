"""Zero-regex deterministic AR closure helpers for Stage 2 and Stage 3."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from agents_remember.application.knowledge_worklist.classify import COVERING_CLASSES
from agents_remember.application.knowledge_writer import handoff as _ar_ho
from agents_remember.application.knowledge_writer.handoff import WRITER_OWNED_FIELDS
from agents_remember.application.knowledge_writer.record_keep import KEEPABLE_FIELDS
from agents_remember.application.knowledge_writer.stands_on_patch import parse_patch_target
from agents_remember.memory_quality.knowledge_validator.family_routes import route_covers
from agents_remember.models.knowledge_files.history import MOVED_REANCHOR_REQUIREMENT

from .. import draft as _d
from .dependent_removal import canonical_dependent_removal
from .dtos import owned_handoff_handles_for_subject

_LINK_DROP = (WRITER_OWNED_FIELDS - frozenset({"id"})) | frozenset({"blob", "content", "revision"})
_SUPERSEDED_HINTS = ("supersed", "already covered", "already answered", "no open unexplained")


def _strip_link(v: Any) -> Any:
    if not isinstance(v, Mapping):
        return copy.deepcopy(v)
    out = {k: copy.deepcopy(x) for k, x in v.items() if k not in _LINK_DROP}
    if isinstance(anc := out.get("anchor"), Mapping):
        out["anchor"] = {k: copy.deepcopy(x) for k, x in anc.items() if k not in _LINK_DROP}
    return out


def strip_writer_owned_fields(record: _d.Row) -> _d.Row:
    out = copy.deepcopy(record)
    if not isinstance(fields := out.get("fields"), dict):
        return out
    out["fields"] = {k: v for k, v in fields.items() if k not in WRITER_OWNED_FIELDS}
    if isinstance(patch := out["fields"].get("stands_on_patch"), dict):
        for k in ("add", "remove"):
            if isinstance(patch.get(k), list):
                patch[k] = [_strip_link(it) for it in patch[k]]
        if isinstance(patch.get("update"), list):
            patch["update"] = [
                {**it, **{u: _strip_link(it[u]) for u in ("old", "new") if u in it}}
                if isinstance(it, Mapping)
                else it
                for it in patch["update"]
            ]
    return out


def sanitize_keep_row(
    row: _d.Row, base: Mapping[str, Any] | None, *, kind: str = "invariant"
) -> _d.Row:
    out, keepable = strip_writer_owned_fields(row), KEEPABLE_FIELDS.get(kind, frozenset())
    if not keepable:
        out.pop("keep", None)
        return out
    fields = _d.as_map(out.get("fields"))
    keep = [
        k
        for x in (out.get("keep") or ())
        if (k := str(x)) in keepable and k not in fields and (not base or base.get(k) is not None)
    ]
    if base:
        keep += [
            f
            for f in sorted(keepable)
            if f not in fields and base.get(f) is not None and f not in keep
        ]
    out.pop("keep", None)
    if keep:
        out["keep"] = keep
    return out


def sanitize_record_for_store(
    row: _d.Row,
    memory_root: Path,
    *,
    fallback_base: Mapping[str, Any] | None = None,
    default_kind: str = "",
) -> _d.Row:
    kind, rid = _d.sval(row, "kind", default_kind), _d.sval(row, "id")
    base = (_d.load_stored_record(memory_root, rid) if rid else None) or fallback_base
    return sanitize_keep_row(row, base, kind=kind)


def _merge_unresolvable_removes(patch: _d.Row, links: Sequence[Any]) -> list[Any]:
    rm, lfn = list(patch.get("remove") or ()), _ar_ho.read_locator
    seen = {p.exact_key for x in rm for p, e in (parse_patch_target(x, lfn),) if e is None and p}
    for raw in _d.as_maps(links):
        kind = _d.sval(raw, "kind")
        if kind == "anchor" and "anchor" not in raw and raw.get("path") and raw.get("locator"):
            d: _d.Row = {
                "kind": "anchor",
                "anchor": {"path": str(raw["path"]), "locator": copy.deepcopy(raw["locator"])},
            }
            if raw.get("heading"):
                d["heading"] = str(raw["heading"])
            desc = _strip_link(d)
        elif kind in ("file", "anchor", "record"):
            desc = _strip_link(raw)
        else:
            continue
        p, err = parse_patch_target(desc, _ar_ho.read_locator)
        k = p.exact_key if err is None and p else None
        if (k is not None and k in seen) or desc in rm:
            continue
        if k is not None:
            seen.add(k)
        rm.append(desc)
    return rm


def sanitize_dependent_record(
    record: _d.Row,
    dependent_id: str,
    document: str,
    *,
    leaf_id: str,
    unresolvable_links: Sequence[Any] | None = None,
) -> _d.Row:
    if record.get("remove") is True:
        return canonical_dependent_removal(dependent_id)
    out = strip_writer_owned_fields(record)
    out.pop("remove", None)
    out.update(kind="dependent", id=dependent_id, key=dependent_id)
    fields = dict(_d.as_map(out.get("fields")))
    fields["document"] = document
    if not any(k in fields for k in ("defer", "redefer", "lift")):
        conf = dict(_d.as_map(fields.get("confirmed")))
        conf.setdefault("statement", "Confirmed against current code.")
        fields["confirmed"] = {**conf, "task": leaf_id, "role": "curator"}
    if "stands_on_patch" in fields:
        fields.pop("stands_on", None)
    if unresolvable_links:
        patch = dict(_d.as_map(fields.get("stands_on_patch")))
        if rm := _merge_unresolvable_removes(patch, unresolvable_links):
            patch["remove"], fields["stands_on_patch"] = rm, patch
    out["fields"] = fields
    return out


def normalize_record_for_handoff(record: Mapping[str, Any], *, index_hint: int = 0) -> _d.Row:
    clean = {k: copy.deepcopy(v) for k, v in record.items() if k in _d.HANDOFF_RECORD_KEYS}
    clean["key"] = _d.deterministic_record_key(clean, index_hint)
    if _d.sval(clean, "kind") not in KEEPABLE_FIELDS:
        clean.pop("keep", None)
    return clean


def normalize_history_row_for_handoff(row: Mapping[str, Any]) -> _d.Row:
    clean = {k: copy.deepcopy(v) for k, v in row.items() if k in _d.HANDOFF_ROW_KEYS}
    if _d.sval(clean, "subject").startswith("FAM-") and not clean.get("because"):
        clean.pop("because", None)
    return clean


def sync_attached_invariant_covers(
    draft: _d.HandoffDraft,
    provenance: _d.ProvenanceLedger | None = None,
    *,
    allow_disposition_flip: bool = True,
    known_entries: Sequence[_d.Row] = (),
) -> list[_d.Row]:
    by_inv: dict[str, list[str]] = {}
    for e in (x for x in draft.entries if x.get("target") or x.get("proofs")):
        if (iid := _d.sval(e, "invariant_id")).startswith("INV-") and (eid := _d.sval(e, "id")):
            by_inv.setdefault(iid, []).append(eid)
    all_entries, changes = (*draft.entries, *known_entries), []
    for row in draft.history:
        if not (subj := _d.sval(row, "subject")).startswith("INV-"):
            continue
        valid_ho = owned_handoff_handles_for_subject(subj, all_entries, require_sidecar=True)
        covs = [
            c
            for c in (row.get("covers") or ())
            if not (isinstance(c, Mapping) and "handoff" in c and str(c["handoff"]) not in valid_ho)
        ]
        ex = {str(c["handoff"]) for c in covs if isinstance(c, Mapping) and "handoff" in c}
        added = [eid for eid in by_inv.get(subj, ()) if eid not in ex]
        covs.extend({"handoff": eid} for eid in added)
        if covs:
            row["covers"] = covs
        else:
            row.pop("covers", None)
        if added and row.get("disposition") in ("moved", "no_impact") and allow_disposition_flip:
            rec = {"kind": "sync_attached_covers_promote", "subject": subj, "added": added}
            row["disposition"] = "extended"
            row.pop("effect", None)
            changes.append(rec)
            if provenance is not None:
                provenance.deterministic_alignments.append(rec)
    return changes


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
) -> tuple[str, list[str]]:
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
        return fid, []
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
    return fid, unc


def _collect_member_paths(draft: _d.HandoffDraft) -> dict[str, set[str]]:
    member_paths: dict[str, set[str]] = {}
    for e in draft.entries:
        paths = {p for t in _d.as_maps(e.get("target")) if (p := _d.sval(t, "path"))}
        if not paths:
            continue
        if eid := _d.sval(e, "id"):
            member_paths.setdefault(f"handoff:{eid}", set()).update(paths)
        if (iid := _d.sval(e, "invariant_id")).startswith("INV-"):
            member_paths.setdefault(iid, set()).update(paths)
    return member_paths


def _normalize_family_examined(draft: _d.HandoffDraft) -> None:
    for row in draft.history:
        if _d.sval(row, "subject").startswith("FAM-") and isinstance(
            ex := row.get("examined"), list
        ):
            row["examined"] = [
                str(v) for x in ex if (v := x.get("id") if isinstance(x, Mapping) else x)
            ]


_FAMILY_KEEP_NON_ROUTES = ("title", "guarantee", "members", "admission")


def _record_synthesized_family_prov(fid: str, provenance: _d.ProvenanceLedger | None) -> None:
    if provenance is None:
        return
    src = next(
        (i for i in reversed(provenance.items) if i.item_kind == "history" and i.item_key == fid),
        next((i for i in reversed(provenance.items) if i.item_kind == "entry"), None),
    )
    if src is not None:
        args = (src.source_call_id, src.phase, src.prompt_sha256, src.model_reasoning)
        provenance.record(_d.ProvenanceItem("record", fid, *args, src.parent_call_ids))


def _apply_stored_family_routes(
    draft: _d.HandoffDraft,
    member_paths: Mapping[str, set[str]],
    memory_root: Path,
    handled_fids: set[str],
    provenance: _d.ProvenanceLedger | None,
) -> list[tuple[str, list[str]]]:
    fdir = memory_root / "knowledge" / "families"
    if not fdir.is_dir() or not member_paths:
        return []
    added: list[tuple[str, list[str]]] = []
    for p in sorted(fdir.glob("FAM-*.json")):
        base = _d.read_json_dict(p)
        fid = _d.sval(base, "id")
        if (
            not fid
            or fid in handled_fids
            or "retired" in (_d.sval(base, "status").lower(), _d.sval(base, "state").lower())
        ):
            continue
        need = {fp for m in _stored_member_ids(base) for fp in member_paths.get(m, ())}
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
        _record_synthesized_family_prov(fid, provenance)
        added.append((fid, unc))
    return added


def _flip_family_history(draft: _d.HandoffDraft, fid: str, unc: list[str]) -> None:
    found = False
    for row in draft.history:
        if _d.sval(row, "subject") == fid:
            found = True
            if row.get("disposition") == "no_impact":
                row["disposition"] = "rerouted"
    if not found and fid:
        draft.upsert_history(
            {
                "subject": fid,
                "disposition": "rerouted",
                "reason": f"Extended family routes for member paths: {', '.join(unc)}",
            }
        )


def sync_family_member_routes(
    draft: _d.HandoffDraft,
    *,
    memory_root: Path,
    provenance: _d.ProvenanceLedger | None = None,
    allow_disposition_flip: bool = True,
) -> list[_d.Row]:
    member_paths = _collect_member_paths(draft)
    _normalize_family_examined(draft)
    changes: list[_d.Row] = []
    handled: set[str] = set()
    updates: list[tuple[str, list[str]]] = []
    for rec in draft.records:
        if _d.sval(rec, "kind") != "family":
            continue
        fid, unc = _add_uncovered_routes(rec, member_paths, memory_root)
        if fid:
            handled.add(fid)
        if unc:
            updates.append((fid, unc))
    updates.extend(
        _apply_stored_family_routes(draft, member_paths, memory_root, handled, provenance)
    )
    for fid, unc in updates:
        changes.append({"kind": "sync_family_routes", "family": fid, "added_routes": unc})
        if provenance is not None:
            provenance.deterministic_alignments.append(changes[-1])
        if allow_disposition_flip:
            _flip_family_history(draft, fid, unc)
    return changes


def resolve_one_based_index(raw_index: Any, length: int) -> int | None:
    """Convert AR's 1-based where_index into a validated 0-based list index."""
    if isinstance(raw_index, bool) or not isinstance(raw_index, int):
        return None
    pos = raw_index - 1
    return pos if 0 <= pos < length else None


def _problem_history_subjects(draft: _d.HandoffDraft, problems: Sequence[Any]) -> set[str]:
    subjs, n = set[str](), len(draft.history)
    for p in _d.as_maps(problems):
        tid = _d.sval(p, "target_id")
        sec, idx = _d.sval(p, "where_section"), p.get("where_index")
        if sec == "history" and (pos := resolve_one_based_index(idx, n)) is not None:
            row_subj = _d.sval(draft.history[pos], "subject")
            if row_subj and (not tid or tid == row_subj):
                subjs.add(row_subj)
            elif tid:
                subjs.add(tid)
            continue
        if tid:
            subjs.add(tid)
            continue
        where = _d.sval(p, "where")
        if (
            where.startswith("history[")
            and where.endswith("]")
            and (ns := where[8:-1]).isdigit()
            and (pos := resolve_one_based_index(int(ns), n)) is not None
            and (s := _d.sval(draft.history[pos], "subject"))
        ):
            subjs.add(s)
    return subjs


def align_unreanchored_moved_rows(
    draft: _d.HandoffDraft, problems: Sequence[Any], prov: _d.ProvenanceLedger
) -> list[str]:
    req = MOVED_REANCHOR_REQUIREMENT
    hit = [p for p in problems if req in str(p.get("message") if isinstance(p, Mapping) else p)]
    targets, aligned = _problem_history_subjects(draft, hit), []
    for row in draft.history:
        if (subj := _d.sval(row, "subject")) in targets and row.get("disposition") == "moved":
            row["disposition"] = "no_impact"
            row.pop("effect", None)
            if isinstance(row.get("covers"), list):
                row["covers"] = [
                    c for c in row["covers"] if not (isinstance(c, Mapping) and "handoff" in c)
                ]
            aligned.append(subj)
            prov.baseline_dispositions[subj] = "no_impact"
            prov.deterministic_alignments.append(
                {"kind": "align_unreanchored_moved", "subject": subj}
            )
    return aligned


def cleanup_superseded_same_file_hunks(
    draft: _d.HandoffDraft,
    dry_run_reply: Mapping[str, Any],
    same_file_entry_ids: set[str],
    prov: _d.ProvenanceLedger,
) -> list[str]:
    if not same_file_entry_ids:
        return []
    sf_paths = {
        p
        for e in draft.entries
        if _d.sval(e, "id") in same_file_entry_ids
        for t in _d.as_maps(e.get("target"))
        if (p := _d.sval(t, "path"))
    }
    raw_probs = list(dry_run_reply.get("validationProblems") or dry_run_reply.get("problems") or ())
    sup_probs = [
        p
        for p in _d.as_maps(raw_probs)
        if any(h in _d.sval(p, "message").lower() for h in _SUPERSEDED_HINTS)
        or _d.sval(p, "code") in ("unexplained_hunk_superseded", "superseded_unexplained_hunk")
    ]
    subjs = sorted(_problem_history_subjects(draft, sup_probs))
    removed: list[str] = []
    for s in subjs:
        if not s.startswith("hunk:"):
            continue
        # When sf_paths are present and the hunk carries a path prefix, require path match.
        if sf_paths and "@" in s:
            hpath = s.removeprefix("hunk:").split("@", 1)[0]
            if hpath and hpath not in sf_paths:
                continue
        if draft.remove_history(s):
            removed.append(s)
    prov.deterministic_alignments.extend(
        {"kind": "drop_superseded_hunk", "subject": s} for s in removed
    )
    return removed


_INV_MEANING_FIELDS = frozenset({"statement", "applicability", "conditions", "exclusions"})


def required_cover_ids(kind: Any, anchors: Sequence[_d.Row]) -> list[str]:
    req = [
        k
        for e in anchors
        if (k := _d.sval(e, "id") or _d.sval(e, "entryId"))
        and (
            str(kind) == "stale_invariant"
            or (_d.sval(e, "entryClass") or _d.sval(e, "class")) in COVERING_CLASSES
        )
    ]
    return sorted(set(req))


def check_required_covers(
    bag: Any, hrow: Mapping[str, Any] | None, required: Sequence[str]
) -> None:
    if hrow is None:
        return
    raw_cov = hrow.get("covers")
    if raw_cov is not None and not isinstance(raw_cov, list):
        if not any(p.code == "invalid_covers_shape" for p in bag.items):
            obs = type(raw_cov).__name__
            bag.add("invalid_covers_shape", "covers must be a list", "covers", exp="list", obs=obs)
        return
    if not required:
        return
    covered = {
        c.strip() if isinstance(c, str) else _d.sval(_d.as_map(c), "id") for c in (raw_cov or ())
    }
    if missing := sorted(set(required) - covered):
        msg = f"history_row.covers MUST include {{'id': ...}} for {missing} (touched/stale anchors)"
        bag.add("missing_required_covers", msg, "covers")


def _check_entry_proof_test_keys(bag: Any, entries: Sequence[_d.Row]) -> None:
    for i, e in enumerate(entries):
        if isinstance(raw_p := e.get("proofs"), list):
            for pi, prf in enumerate(raw_p):
                if isinstance(prf, Mapping) and not prf.get("test"):
                    msg = f"proofs[{pi}] missing 'test' key — use {{'test':'<path>::<name>','facet':'...'}}"
                    bag.add("missing_proof_test", msg, f"proofs[{pi}].test", i, sec="entries")


def has_retained_handoff_entry(
    existing_handles: frozenset[str], ans: Mapping[str, Any], *, bag: Any = None
) -> bool:
    raw = ans.get("withdraw_entry_ids")
    if raw is not None and (not isinstance(raw, list) or any(not isinstance(w, str) for w in raw)):
        if bag is not None:
            kw = {"exp": "list[str]", "obs": type(raw).__name__}
            bag.add(
                "invalid_withdraw_entry_ids",
                "withdraw_entry_ids must be a list of strings",
                "withdraw_entry_ids",
                **kw,
            )
        return False
    if not existing_handles:
        return False
    return bool(existing_handles - {w.strip() for w in (raw or ()) if w.strip()})


def check_non_changed_invariant_edits(
    bag: Any,
    disp: str,
    payload: tuple[Sequence[_d.Row], Sequence[_d.Row]],
    *,
    corpus: str,
    has_existing_entry: bool = False,
) -> None:
    entries, records = payload
    _check_entry_proof_test_keys(bag, entries)
    if disp not in ("extended", "moved", "no_impact"):
        return
    subj = str(bag.target)
    if (
        disp == "extended"
        and not has_existing_entry
        and not any(
            (not _d.sval(e, "invariant_id") or _d.sval(e, "invariant_id") == subj)
            and (e.get("target") or e.get("proofs"))
            for e in entries
        )
    ):
        bag.add(
            "extended_requires_added_entry",
            "disposition='extended' REQUIRES at least one entry in entries[] (with 'id', "
            "'invariant_id', 'keep':['statement'], and 'target' or 'proofs') so the row covers "
            "a newly added realization/proof; otherwise use 'not_affected'/'moved'/'no_impact' "
            "(or 'changed' + effect to modify stored record text)",
            "entries",
            sec="entries",
        )
    stored = {ln.strip() for ln in corpus.splitlines() if ln.strip()}
    for i, e in enumerate(entries):
        iid = _d.sval(e, "invariant_id")
        if iid and iid != subj:
            continue
        stmt = _d.sval(e, "statement")
        if (stmt and stmt not in stored) or "scope" in e or "scope_updates" in e:
            bag.add(
                "extended_forbids_statement_edit",
                f"{disp!r} keeps K_B invariant statement/scope unchanged; set keep=['statement'] "
                "and omit statement/scope (or use disposition='changed' + effect)",
                "statement",
                i,
                sec="entries",
            )
    for i, r in enumerate(records):
        rid = _d.sval(r, "id") or _d.sval(r, "key")
        if rid == subj and (set(_d.as_map(r.get("fields"))) & _INV_MEANING_FIELDS):
            bag.add(
                "extended_forbids_record_edit",
                f"{disp!r} keeps K_B revision unchanged; omit records[] for {subj} "
                "(or use disposition='changed' + effect)",
                "fields",
                i,
                sec="records",
            )


_S2_INTERNAL_KEYS = frozenset({"_raw_diffs", "_raw_diff", "_raw_brief"})


def strip_stage2_internal(items: Sequence[_d.Row], *, restore_diffs: bool) -> list[_d.Row]:
    out: list[_d.Row] = []
    for it in items:
        row = {k: v for k, v in it.items() if k not in _S2_INTERNAL_KEYS}
        if restore_diffs:
            if "_raw_diffs" in it:
                row["diffs"] = dict(it["_raw_diffs"])
            if "_raw_diff" in it:
                row["diff"] = it["_raw_diff"]
        out.append(row)
    return out


def compact_invariant_facts(facts: Mapping[str, Any], shared_diff_files: frozenset[str]) -> _d.Row:
    out = dict(facts)
    if shared_diff_files and isinstance(hunks := out.get("hunks"), list):
        out["hunks"] = [
            (
                {**dict(h), "diffText": "(see LEAF SHARED CONTEXT)"}
                if isinstance(h, Mapping)
                and _d.sval(h, "path") in shared_diff_files
                and h.get("diffText")
                else h
            )
            for h in hunks
        ]
    return out


def build_same_file_items(
    same_by_file: Mapping[str, Sequence[_d.Row]],
    file_diffs: Mapping[str, str],
    shared_diff_files: frozenset[str],
    known_outcomes: Mapping[str, Any],
    linked_paths: dict[str, list[str]],
) -> tuple[list[_d.Row], dict[str, frozenset[str]]]:
    sf, owned_map = list[_d.Row](), dict[str, frozenset[str]]()
    for src, briefs in sorted(same_by_file.items()):
        raw_d = file_diffs.get(src, "")
        sh_d = "(see LEAF SHARED CONTEXT)" if src in shared_diff_files else raw_d
        for b in briefs:
            if (bid := str(b["id"])) not in known_outcomes:
                lp = linked_paths.setdefault(bid, [])
                if src not in lp:
                    lp.append(src)
                    lp.sort()
                key = f"{src}::{bid}"
                owned_map[key] = frozenset(str(x) for x in (b.get("owned_entry_ids") or ()) if x)
                it: _d.Row = {"id": key, "path": src, "invariant_id": bid}
                sf.append(it | {"brief": b, "diff": sh_d, "_raw_diff": raw_d})
    return sf, owned_map
