"""Stage 2A quote-grounding and unexplained-hunk admission/collection helpers (0 regexes, 0 writes)."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from typing import Any

from agents_remember.models.knowledge_files import unexplained as _unexp

from .. import batching as _batch
from .. import bundle_gate as _bg
from .. import draft as _d
from . import closure as _cl
from . import dependent_removal as _dr
from . import dtos as _dtos

_UNEXPLAINED_DECISIONS = ("no_invariant", "attach", "author")


def quote_corpus(brief: Mapping[str, Any] | None, base: Mapping[str, Any] | None) -> str:
    parts: list[str] = []
    for src in (_d.as_map(brief), _d.as_map(base)):
        parts.extend(v for k in ("title", "statement", "applicability") if (v := _d.sval(src, k)))
        for lk in ("conditions", "exclusions"):
            parts.extend(v for x in (src.get(lk) or ()) if (v := str(x).strip()))
        for p in _d.as_maps(src.get("proofs")):
            parts.extend(v for pk in ("test", "facet") if (v := _d.sval(p, pk)))
    return "\n".join(parts)


def _norm_keep(entry: _d.Row, subj: str, prov: _d.ProvenanceLedger | None = None) -> _d.Row:
    out = copy.deepcopy(entry)
    if "statement" not in out and "keep" not in out and out.get("invariant_id"):
        out["keep"] = ["statement"]
        if prov is not None:
            al = {"kind": "inject_keep_statement", "subject": subj, "entry": out.get("id")}
            prov.deterministic_alignments.append(al)
    return out


def _grounded(dq: str, rq: str, diffs: Mapping[str, str], corpus: str) -> bool:
    dq, rq = dq.strip(), rq.strip()
    if len(dq) < 6 or len(rq) < 6:
        return False
    in_d = any(_batch.validate_quote_grounding(dq, t, is_diff=True) for t in diffs.values() if t)
    return in_d and _batch.validate_quote_grounding(rq, corpus, is_diff=False)


def _check_map_lists(bag: _dtos.ProblemBag, ans: Mapping[str, Any], names: Sequence[str]) -> None:
    for name in names:
        raw = ans.get(name)
        if raw is not None and (
            not isinstance(raw, list) or any(not isinstance(x, Mapping) for x in raw)
        ):
            sec = (
                "records" if name == "records" else ("entries" if name == "entries" else "history")
            )
            bag.add(f"invalid_{name}_shape", f"{name} must be a list of objects", name, sec=sec)


def _check_unexp_entry(
    bag: _dtos.ProblemBag, dec: str, e: _d.Row, i: int, known: frozenset[str]
) -> None:
    inv_id = _d.sval(e, "invariant_id")
    if dec == "attach":
        if not inv_id or (known and inv_id not in known):
            bag.add("unknown_attach_invariant", "unknown attach invariant_id", "invariant_id", i)
        ne = _norm_keep(e, bag.target)
        bag.extend(_dtos.validate_entry_problems(ne, subject=bag.target, new_rule=False, index=i))
        return
    if inv_id:
        bag.add("author_forbids_invariant_id", "author omits invariant_id", "invariant_id", i)
    if not isinstance(e.get("admission"), Mapping):
        bag.add("missing_admission", "author requires admission", "admission", i)
    bag.extend(_dtos.validate_entry_problems(e, subject=bag.target, new_rule=True, index=i))


def _allowed_unexplained_decisions(item: Mapping[str, Any]) -> tuple[str, ...]:
    facts = _d.as_map(item.get("facts"))
    if item.get("deleteOnly") is True or facts.get("deleteOnly") is True:
        return (_unexp.NO_INVARIANT,)
    raw_admits = item.get("admits") if "admits" in item else facts.get("admits")
    if isinstance(raw_admits, Sequence) and not isinstance(raw_admits, (str, bytes)):
        allowed = tuple(d for d in _UNEXPLAINED_DECISIONS if d in raw_admits)
        if allowed:
            return allowed
    return _UNEXPLAINED_DECISIONS


def _validate_unexplained(
    item: Mapping[str, Any], ans: Mapping[str, Any], known: frozenset[str]
) -> str | None:
    subj, dec = _d.sval(item, "id"), _d.sval(ans, "decision")
    bag = _dtos.ProblemBag(subj, "entries")
    if dec not in _UNEXPLAINED_DECISIONS:
        bag.add("invalid_decision", f"bad decision {dec!r}", sec="history")
        return bag.format()
    allowed = _allowed_unexplained_decisions(item)
    if dec not in allowed:
        bag.add(
            "unadmitted_decision",
            f"decision {dec!r} is not admitted for {subj}; admitted: {list(allowed)}",
            sec="history",
        )
        return bag.format()
    _check_map_lists(bag, ans, ("entries", "records", "history_rows"))
    entries, records, hrows = (
        _d.as_maps(ans.get("entries")),
        _d.as_maps(ans.get("records")),
        _d.as_maps(ans.get("history_rows")),
    )
    _dr.check_forbidden_record_removes(bag, records)
    if dec == "no_invariant":
        if entries or records:
            bag.add("stray_payload_on_no_invariant", "no_invariant forbids entries/records")
        elif not bag.items:
            row = {
                "subject": subj,
                "disposition": "no_invariant",
                "reason": _d.sval(ans, "reason", "local change"),
            }
            bag.extend(_dtos.validate_handoff_payload_problems([], [], [row]))
        return bag.format()
    if dec == "author" and (
        not entries or records or any(_d.sval(h, "subject") == subj for h in hrows)
    ):
        bag.add("invalid_author_shape", "author requires entries[] only")
    if dec == "attach" and not entries:
        bag.add("missing_attach_entry", "attach requires an entry")
    for i, e in enumerate(entries):
        _check_unexp_entry(bag, dec, e, i, known)
    if not bag.items:
        norm_e = [_norm_keep(e, subj) if dec == "attach" else e for e in entries]
        norm_h = [
            _cl.normalize_history_row_for_handoff(h) for h in hrows if _d.sval(h, "subject") != subj
        ]
        bag.extend(_dtos.validate_handoff_payload_problems(norm_e, records, norm_h))
    return bag.format()


def _canonical_unexp_row_subject(raw: Mapping[str, Any]) -> str:
    if rs := _d.sval(raw, "rowSubject") or _d.sval(_d.as_map(raw.get("facts")), "row"):
        return rs
    if computed := _unexp.row_subject(raw):
        return computed
    subj = _d.sval(raw, "subject")
    if subj and _unexp.parse_hunk_subject(subj) is not None:
        return f"hunk:{_unexp.hunk_item_id(subj)}"
    return subj


def _admits_no_invariant(raw: Mapping[str, Any]) -> bool:
    if raw.get("satisfiedBy"):
        return False
    cov = _d.sval(raw, "coverageState") or _d.sval(
        _d.as_map(_d.as_map(raw.get("facts")).get("coverage")), "state"
    )
    if cov == "uncovered":
        return False
    admits = raw.get("admits") or _d.as_map(raw.get("facts")).get("admits") or ()
    return not admits or _unexp.NO_INVARIANT in admits


def _raw_unexplained_sources(
    bundle: Mapping[str, Any],
) -> list[tuple[Mapping[str, Any], Any, str, str]]:
    raw_src: list[tuple[Mapping[str, Any], Any, str, str]] = []
    for u in _d.as_maps(bundle.get("unexplainedHunks")):
        if _admits_no_invariant(u) and (rsubj := _canonical_unexp_row_subject(u)):
            k = u.get("worklistItemKind") or "unexplained_hunk"
            raw_src.append((u, k, _d.sval(u, "path"), _d.sval(u, "identicalGroupId", rsubj)))
    for wl in _d.as_maps(_d.as_map(bundle.get("obligations")).get("worklistItems")):
        if wl.get("kind") in ("unexplained_hunk", "unexplained_file") and _admits_no_invariant(wl):
            f = _d.as_map(wl.get("facts"))
            if rsubj := _canonical_unexp_row_subject(wl):
                gid = _d.sval(f, "identicalGroupId", rsubj)
                raw_src.append((wl, wl.get("kind"), _d.sval(f, "path"), gid))
    return raw_src


def _collect_unexplained_items(inp: Any) -> list[_d.Row]:
    s0, items = inp.stage0, list[_d.Row]()
    by_gid: dict[str, _d.Row] = {}
    seen_rows: set[str] = set()
    for rec, kind, path, gid in _raw_unexplained_sources(inp.bundle):
        rsubj = _canonical_unexp_row_subject(rec)
        if not rsubj or rsubj in seen_rows:
            continue
        seen_rows.add(rsubj)
        if gid in by_gid:
            by_gid[gid].setdefault("_group_row_subjects", []).append(rsubj)
            continue
        facts = dict(_d.as_map(rec.get("facts")) or rec)
        for fk in ("deleteOnly", "admits"):
            if fk in rec and fk not in facts:
                facts[fk] = rec[fk]
        raw_d, sh_d, clamped = _bg.resolve_stage2_hunk_diff(
            rec, path, (s0.file_diffs, s0.shared_diff_files), bundle=inp.bundle, subject=rsubj
        )
        if clamped and "diffText" in facts:
            facts["diffText"] = sh_d if path in s0.shared_diff_files else "(see diff)"
        it: _d.Row = {"id": rsubj, "kind": kind, "path": path, "facts": facts, "diff": sh_d}
        it |= {"_raw_diff": raw_d, "_group_row_subjects": [rsubj]}
        by_gid[gid] = it
        items.append(it)
    return items


def _attach_entries_grounded(
    ents: Sequence[_d.Row],
    item: Mapping[str, Any],
    ans: Mapping[str, Any],
    by_id: Mapping[str, Mapping[str, Any]],
    stored_base: Mapping[str, Mapping[str, Any]],
) -> bool:
    if not ents:
        return False
    dq, rq = _d.sval(ans, "diff_quote"), _d.sval(ans, "record_quote")
    hunk_path = _d.sval(item, "path")
    hunk_diff = {hunk_path or "hunk": str(item.get("_raw_diff") or item.get("diff") or "")}
    seen_invs: set[str] = set()
    for e in ents:
        tinv = _d.sval(e, "invariant_id")
        if not tinv:
            return False
        if hunk_path and (tgts := _d.as_maps(e.get("target"))):
            want = hunk_path.lstrip("/")
            if any(_d.sval(t, "path").lstrip("/") != want for t in tgts):
                return False
        if tinv not in seen_invs:
            seen_invs.add(tinv)
            corp = quote_corpus(by_id.get(tinv), stored_base.get(tinv))
            e_dq = _d.sval(e, "diff_quote") or dq
            e_rq = _d.sval(e, "record_quote") or rq
            if not _grounded(e_dq, e_rq, hunk_diff, corp):
                return False
    return True
