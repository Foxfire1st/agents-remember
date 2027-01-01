"""Bounded <=24k Tier-1/Tier-2 candidate brief builder with static-first ordering (0 regexes)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Final

from .. import config as _cfg
from ..bundle_gate import (
    knowledge_change_anchor_ids,
    knowledge_change_anchor_paths,
    load_confined_onboarding_sidecar_json,
)
from ..draft import Row, as_map, as_maps, read_json_dict, sval
from ..prompts import compact_json
from ..stage0.prep import is_test_file

MAX_CANDIDATE_BRIEF_CHARS: Final[int] = 24_000
_TIER2_CAP: Final[int] = 220


def measure_candidate_briefs_chars(briefs: Sequence[Mapping[str, Any]]) -> tuple[int, int]:
    """Return ``(total_serialized_chars, max_single_brief_chars)`` for rendered briefs."""
    if not briefs:
        return 0, 0
    total = len(compact_json(list(briefs)))
    max_one = max(len(compact_json(b)) for b in briefs)
    return total, max_one


def record_brief_telemetry(
    res: Any,
    briefs: Sequence[Mapping[str, Any]],
    *,
    kind: str,
    event_sink: Any = None,
) -> int:
    """Measure rendered candidate briefs, record max chars on Stage2Result, and emit event."""
    total, max_one = measure_candidate_briefs_chars(briefs)
    if total:
        res.max_brief_chars_observed = max(int(getattr(res, "max_brief_chars_observed", 0)), total)
        res.max_single_brief_chars_observed = max(
            int(getattr(res, "max_single_brief_chars_observed", 0)), max_one
        )
        _cfg.emit_pipeline_event(
            event_sink,
            "candidate_briefs_measured",
            briefKind=kind,
            count=len(briefs),
            briefChars=total,
            maxSingleBriefChars=max_one,
            maxBriefCharsObserved=res.max_brief_chars_observed,
        )
    return total


def brief_chars_for_prompt(kind: str, pctx: Any) -> int:
    """Return serialized char length of the candidate briefs attached to a Stage 2 prompt."""
    if kind == "unexplained":
        return measure_candidate_briefs_chars(getattr(pctx, "invariant_briefs", ()))[0]
    if kind == "families":
        return measure_candidate_briefs_chars(getattr(pctx, "family_briefs", ()))[0]
    return 0


def _route_prefixes(paths: Sequence[str]) -> set[str]:
    prefixes: set[str] = set()
    for raw in paths:
        cur = PurePosixPath(raw.strip().lstrip("/")).parent
        while str(cur) not in ("", "."):
            prefixes.add(cur.as_posix())
            cur = cur.parent
    return prefixes


def _trim(text: str) -> str:
    c = " ".join(text.split())
    return c if len(c) <= _TIER2_CAP else c[: _TIER2_CAP - 3].rstrip() + "..."


def _build_tiered(
    catalog: Sequence[Mapping[str, Any]],
    classify: Callable[[str, Mapping[str, Any]], tuple[int, tuple[Any, ...], Row]],
    max_chars: int,
) -> list[Row]:
    seen, rows = set[str](), []
    for raw in catalog:
        if not isinstance(raw, Mapping):
            continue
        rid = sval(raw, "id")
        if (
            not rid
            or rid in seen
            or sval(raw, "state").lower() == "retired"
            or sval(raw, "status").lower() == "retired"
        ):
            continue
        seen.add(rid)
        tier, sort_key, brief = classify(rid, raw)
        rows.append((tier, sort_key, {**brief, "tier": tier}))
    rows.sort(key=lambda r: (r[0], r[1]))
    ordered = [r[2] for r in rows]
    budget, sel, omitted = max(512, max_chars), [], 0
    reserve = len('{"_truncated":true,"omitted_count":99999},')
    for idx, item in enumerate(ordered):
        raw_j = json.dumps([*sel, item], sort_keys=True, separators=(",", ":"))
        if len(raw_j.encode()) + (reserve if idx + 1 < len(ordered) else 0) <= budget:
            sel.append(item)
        else:
            omitted = len(ordered) - len(sel)
            break
    if omitted > 0:
        sel.append({"_truncated": True, "omitted_count": omitted})
    return sel


def build_invariant_candidate_briefs(
    invariant_catalog: Sequence[Mapping[str, Any]],
    stored_base_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    touched_files: Sequence[str] = (),
    flagged_ids: Sequence[str] = (),
    max_chars: int = MAX_CANDIDATE_BRIEF_CHARS,
) -> list[Row]:
    bases = stored_base_by_id or {}
    touched = {p.strip().lstrip("/") for p in touched_files if p.strip()}
    t_routes, flagged = _route_prefixes(list(touched)), set(flagged_ids)

    def _cls(iid: str, raw: Mapping[str, Any]) -> tuple[int, tuple[Any, ...], Row]:
        base = bases.get(iid) or {}
        title = sval(raw, "title") or sval(base, "title")
        stmt = sval(raw, "statement") or sval(base, "statement")
        paths = {
            p.lstrip("/")
            for x in (raw.get("paths") or raw.get("realizedPaths") or ())
            if (p := str(x).strip())
        }
        ov = len(_route_prefixes(list(paths)) & t_routes)
        t1 = iid in flagged or bool(paths & touched) or ov > 0
        row: Row = {"id": iid, "title": title, "statement": stmt if t1 else _trim(stmt)}
        return (1, (iid,), row) if t1 else (2, (-ov, iid), row)

    return _build_tiered(invariant_catalog, _cls, max_chars)


def build_family_candidate_briefs(
    families: Sequence[Mapping[str, Any]],
    *,
    touched_routes: Sequence[str] = (),
    active_inv_ids: Sequence[str] = (),
    max_chars: int = MAX_CANDIDATE_BRIEF_CHARS,
) -> list[Row]:
    r_set = {r.strip().strip("/") for r in touched_routes if r.strip()}
    t_routes = r_set | _route_prefixes(list(r_set))
    if r_set:
        t_routes.add(".")
    inv_set = set(active_inv_ids)

    def _cls(fid: str, raw: Mapping[str, Any]) -> tuple[int, tuple[Any, ...], Row]:
        ms = [s for m in (raw.get("members") or ()) if (s := str(m).strip())]
        rts = {s for r in (raw.get("routes") or ()) if (s := str(r).strip().strip("/"))}
        t1 = bool(set(ms) & inv_set or rts & t_routes)
        guar = sval(raw, "guarantee")
        row: Row = {
            "id": fid,
            "title": sval(raw, "title"),
            "guarantee": guar if t1 else _trim(guar),
            "members": ms,
        }
        return (1 if t1 else 2), (fid,), row

    return _build_tiered(families, _cls, max_chars)


def _is_retired_doc(doc: Mapping[str, Any]) -> bool:
    return sval(doc, "state").lower() == "retired" or sval(doc, "status").lower() == "retired"


def load_same_file_live_invariants(
    memory_root: Path, changed_paths: Sequence[str]
) -> tuple[dict[str, list[Row]], dict[str, Row]]:
    inv_dir, by_id = memory_root / "knowledge" / "invariants", dict[str, Row]()
    for p in sorted(inv_dir.glob("INV-*.json")) if inv_dir.is_dir() else ():
        doc = read_json_dict(p)
        if not _is_retired_doc(doc) and (iid := sval(doc, "id")):
            by_id[iid] = doc
    per_file: dict[str, list[Row]] = {}
    keys = ("id", "title", "statement", "conditions", "exclusions")
    for src in sorted(set(changed_paths)):
        if is_test_file(src):
            continue
        locs: dict[str, list[Any]] = {}
        entry_ids: dict[str, list[str]] = {}
        sc = load_confined_onboarding_sidecar_json(memory_root, src)
        if sc is None:
            continue
        for rel in as_maps(sc.get("realizes")):
            if (iid := sval(rel, "invariant")) in by_id:
                loc = as_map(rel.get("anchor")).get("locator") or rel.get("locator")
                locs.setdefault(iid, []).append(loc)
                if rid := sval(rel, "id"):
                    entry_ids.setdefault(iid, []).append(rid)
        if locs:
            per_file[src] = [
                {
                    **{k: by_id[i].get(k, "") for k in keys},
                    "realized_locators_in_file": locs[i],
                    "owned_entry_ids": sorted(set(entry_ids.get(i, ()))),
                }
                for i in sorted(locs)
            ]
    return per_file, by_id


_S2_INTERNAL_KEYS = frozenset(
    {"_raw_diffs", "_raw_diff", "_raw_brief", "_entry_set_change_ids", "_reanchored_cover_ids"}
)


def strip_stage2_internal(items: Sequence[Row], *, restore_diffs: bool) -> list[Row]:
    out: list[Row] = []
    for it in items:
        row = {k: v for k, v in it.items() if k not in _S2_INTERNAL_KEYS}
        if restore_diffs:
            if "_raw_diffs" in it:
                row["diffs"] = dict(it["_raw_diffs"])
            if "_raw_diff" in it:
                row["diff"] = it["_raw_diff"]
        out.append(row)
    return out


def build_same_file_items(
    same_by_file: Mapping[str, Sequence[Row]],
    file_diffs: Mapping[str, str],
    shared_diff_files: frozenset[str],
    known_outcomes: Mapping[str, Any],
    linked_paths: dict[str, list[str]],
) -> tuple[list[Row], dict[str, frozenset[str]]]:
    sf, owned_map = list[Row](), dict[str, frozenset[str]]()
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
                sf.append(
                    {
                        "id": key,
                        "path": src,
                        "invariant_id": bid,
                        "brief": b,
                        "diff": sh_d,
                        "_raw_diff": raw_d,
                    }
                )
    return sf, owned_map


@dataclass
class MergedInvariantSource:
    iid: str
    kind: Any
    owned: frozenset[str]
    required_cover_ids: list[str]
    paths: set[str]
    hunks: list[Row]
    facts: Row


def _hunk_key(hunk: Mapping[str, Any]) -> tuple[str, str, str]:
    loc = sval(hunk, "hunkSubject") or sval(hunk, "diffBlockHeader") or str(hunk.get("baseSpan"))
    return sval(hunk, "path"), loc, sval(hunk, "diffText")[:64]


def _merge_anchor_rows(existing: list[Row], incoming: Sequence[Row]) -> list[Row]:
    by_id: dict[str, int] = {}
    out: list[Row] = []
    for raw in (*existing, *incoming):
        row = dict(raw)
        eid = sval(row, "entryId") or sval(row, "id")
        if not eid:
            out.append(row)
        elif eid not in by_id:
            by_id[eid] = len(out)
            out.append(row)
        else:
            prev = out[by_id[eid]]
            out[by_id[eid]] = {
                **row,
                **prev,
                **(
                    {"knowledgeChange": row["knowledgeChange"]}
                    if row.get("knowledgeChange") and not prev.get("knowledgeChange")
                    else {}
                ),
            }
    return out


def _merge_kc_groups(
    existing: Mapping[str, Any], incoming: Mapping[str, Any]
) -> dict[str, list[Row]]:
    ex_src = (
        as_map(existing.get("knowledgeChanges")) if "knowledgeChanges" in existing else existing
    )
    in_src = (
        as_map(incoming.get("knowledgeChanges")) if "knowledgeChanges" in incoming else incoming
    )
    merged: dict[str, list[Row]] = {}
    for key in ("added", "retired", "reanchored"):
        seen: set[str] = set()
        items: list[Row] = []
        for raw in (*as_maps(ex_src.get(key)), *as_maps(in_src.get(key))):
            eid = sval(raw, "id") or sval(raw, "entryId")
            if eid and eid in seen:
                continue
            if eid:
                seen.add(eid)
            items.append(dict(raw))
        merged[key] = items
    return merged


def _merge_into_bucket(
    cur: dict[str, Any],
    kind: Any,
    ents: list[Row],
    facts: Mapping[str, Any],
    hunks: list[Row],
) -> None:
    if str(kind) == "stale_invariant":
        cur["kind"] = "stale_invariant"
        if "worklistItemKind" in cur["facts"]:
            cur["facts"]["worklistItemKind"] = "stale_invariant"
    for h in hunks:
        hk = _hunk_key(h)
        if hk not in cur["hunk_keys"]:
            cur["hunk_keys"].add(hk)
            cur["hunks"].append(dict(h))
    cur["anchors"] = _merge_anchor_rows(cur["anchors"], as_maps(facts.get("anchors")) or ents)
    cur_facts = cur["facts"]
    kc = _merge_kc_groups(cur_facts, facts)
    if any(kc.values()):
        cur_facts["knowledgeChanges"] = kc
    if cur["anchors"]:
        cur_facts["anchors"] = cur["anchors"]
    if cur["hunks"]:
        cur_facts["hunks"] = cur["hunks"]


def merge_invariant_source_rows(
    rows: Sequence[tuple[str, Any, list[Row], Mapping[str, Any], list[Row]]],
    required_cover_fn: Callable[..., list[str]],
) -> list[MergedInvariantSource]:
    """Merge all open ``linkedItems``/worklist rows per ``INV-*`` matching gate predicates 1:1."""
    buckets: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for iid, kind, ents, facts, hunks in rows:
        if not iid:
            continue
        row_owned = {k for e in ents if (k := sval(e, "id") or sval(e, "entryId"))} | set(
            knowledge_change_anchor_ids(facts)
        )
        row_req = set(required_cover_fn(kind, ents, facts=facts))
        row_paths = (
            {p for e in ents if (p := sval(e, "path"))}
            | {p for h in hunks if (p := sval(h, "path"))}
            | knowledge_change_anchor_paths(facts)
        )
        if iid not in buckets:
            order.append(iid)
            buckets[iid] = {
                "kind": kind,
                "owned": set(row_owned),
                "req": set(row_req),
                "paths": set(row_paths),
                "hunks": [dict(h) for h in hunks],
                "hunk_keys": {_hunk_key(h) for h in hunks},
                "facts": dict(facts),
                "anchors": [dict(e) for e in (as_maps(facts.get("anchors")) or ents)],
            }
            continue
        cur = buckets[iid]
        cur["owned"].update(row_owned)
        cur["req"].update(row_req)
        cur["paths"].update(row_paths)
        _merge_into_bucket(cur, kind, ents, facts, hunks)
    return [
        MergedInvariantSource(
            iid=iid,
            kind=buckets[iid]["kind"],
            owned=frozenset(buckets[iid]["owned"]),
            required_cover_ids=sorted(buckets[iid]["req"]),
            paths=buckets[iid]["paths"],
            hunks=buckets[iid]["hunks"],
            facts=buckets[iid]["facts"],
        )
        for iid in order
    ]


@dataclass(frozen=True, slots=True)
class DowngradeGuard:
    """Writer-compatibility context checked before downgrading ungrounded invariant replies."""

    entry_set_change_ids: frozenset[str] = frozenset()
    reanchored_cover_ids: frozenset[str] | None = None
    memory_root: Path | None = None
    code_root: Path | None = None


def classify_fact_cover_changes(facts: Mapping[str, Any]) -> tuple[frozenset[str], frozenset[str]]:
    set_changes, reanchored = set[str](), set[str]()
    kc = as_map(facts.get("knowledgeChanges")) if "knowledgeChanges" in facts else facts
    for key in ("added", "retired"):
        set_changes.update(
            eid for it in as_maps(kc.get(key)) if (eid := sval(it, "id") or sval(it, "entryId"))
        )
    reanchored.update(
        eid
        for it in as_maps(kc.get("reanchored"))
        if (eid := sval(it, "id") or sval(it, "entryId"))
    )
    for anc in as_maps(facts.get("anchors") or facts.get("entries") or facts.get("covers")):
        if not (eid := sval(anc, "id") or sval(anc, "entryId")):
            continue
        cls, kchg = (
            sval(anc, "entryClass") or sval(anc, "class"),
            sval(anc, "knowledgeChange"),
        )
        if cls in ("added", "retired", "deleted") or kchg in ("added", "retired", "deleted"):
            set_changes.add(eid)
        elif cls in ("moved", "reanchored", "shifted", "edited") or kchg == "reanchored":
            reanchored.add(eid)
    return frozenset(set_changes), frozenset(reanchored)


def sidecar_entry_present(memory_root: Path, entry_id: str) -> bool:
    onb = memory_root / "onboarding"
    if not onb.is_dir():
        return False
    for sidecar in sorted(onb.rglob("*.json")):
        if sidecar.name.endswith(".index.json"):
            continue
        doc = read_json_dict(sidecar)
        if any(
            sval(it, "id") == entry_id
            for sec in ("realizes", "proves")
            for it in as_maps(doc.get(sec))
        ):
            return True
    return False


def _non_removing_path_covers(ans: Mapping[str, Any]) -> dict[str, str]:
    covers = as_map(ans.get("history_row")).get("covers")
    if not isinstance(covers, list):
        return {}
    out: dict[str, str] = {}
    for c in covers:
        if isinstance(c, Mapping) and c.get("remove") is not True:
            cid, path = sval(c, "id"), sval(c, "path")
            if cid and path:
                out[cid] = path
    return out


def _path_cover_resolvable(code_root: Path | None, rel_path: str | None) -> bool:
    if not rel_path:
        return False
    pure = PurePosixPath(rel_path)
    if pure.is_absolute() or ".." in pure.parts:
        return False
    if code_root is None:
        return True
    base = code_root.resolve()
    target = (base / rel_path).resolve()
    return target.is_relative_to(base) and target.is_file()


def downgrade_incompatibility_reason(
    ans: Mapping[str, Any],
    req_ids: Sequence[str],
    guard: DowngradeGuard | None = None,
) -> str | None:
    """Return refusal reason if downgrading an ungrounded reply to ``moved`` breaks writer rules."""
    if not req_ids:
        return None
    g = guard or DowngradeGuard()
    if bad := [cid for cid in req_ids if cid in g.entry_set_change_ids]:
        return f"cannot downgrade ungrounded disposition to 'moved': required cover(s) {bad} are added/retired entry-set changes"
    if g.memory_root is not None and (
        missing := [cid for cid in req_ids if not sidecar_entry_present(g.memory_root, cid)]
    ):
        return f"cannot downgrade ungrounded disposition to 'moved': required cover(s) {missing} are absent from candidate memory"
    if g.reanchored_cover_ids is not None:
        path_covers = _non_removing_path_covers(ans)
        unresolved = [
            cid
            for cid in req_ids
            if cid not in g.reanchored_cover_ids
            and not _path_cover_resolvable(g.code_root, path_covers.get(cid))
        ]
        if unresolved:
            return f"cannot downgrade ungrounded disposition to 'moved': required cover(s) {unresolved} lack re-anchored or resolvable path covers"
        if not any(cid in g.reanchored_cover_ids for cid in req_ids):
            return "cannot downgrade ungrounded disposition to 'moved': no required cover is re-anchored for writer validation"
    return None


def clean_downgraded_covers(covers: Any, *, required_ids: Sequence[str], disp: str) -> list[Any]:
    cleaned: list[Any] = []
    present: set[str] = set()
    for item in covers if isinstance(covers, list) else ():
        if isinstance(item, Mapping):
            if "handoff" in item or item.get("remove") is True:
                continue
            entry = dict(item)
            if disp == "no_impact":
                entry.pop("path", None)
            if cid := sval(entry, "id"):
                present.add(cid)
            cleaned.append(entry)
        elif isinstance(item, str) and (cid := item.strip()):
            present.add(cid)
            cleaned.append(cid)
    for req_id in required_ids:
        if req_id not in present:
            cleaned.append({"id": req_id})
            present.add(req_id)
    return cleaned
