"""Stage 2B family open-history preservation and changed-row validation helpers (0 regexes, 0 writes)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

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
    if _is_unchanged_family_restatement(item, prior):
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
