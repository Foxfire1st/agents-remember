"""Authoritative per-subject Stage 3 cover ownership, required covers, and draft diff paths (0 re)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import draft as _d
from ..stage2 import closure as _cl
from ..stage2.dtos import owned_handoff_handles_for_subject

if TYPE_CHECKING:
    from .rejudge import Stage3Inputs


@dataclass(frozen=True, slots=True)
class SubjectCoverEvidence:
    """Authoritative cover ownership and required-cover truth for one invariant subject."""

    owned_entry_ids: frozenset[str]
    required_cover_ids: tuple[str, ...]
    existing_handoff_handles: frozenset[str]


@dataclass(frozen=True, slots=True)
class _CoverMaps:
    bundle: Mapping[str, Any]
    owned_by_inv: Mapping[str, Sequence[str]]
    required_by_inv: Mapping[str, Sequence[str]]
    draft_entry_ids: frozenset[str]
    sidecar_by_inv: Mapping[str, frozenset[str]] | None = None


def _parse_legacy_where(raw: str) -> tuple[str, str, str]:
    sec, idx, tgt = "", "", ""
    if "[" in raw and "]" in raw:
        head, _, tail = raw.partition("[")
        num, _, rest = tail.partition("]")
        if head in ("entries", "records", "history") and num.isascii() and num.isdigit():
            sec, idx = head, num
            if "(" in rest and ")" in rest:
                tgt = rest.partition("(")[2].partition(")")[0].strip()
    return sec, idx, tgt


def _prob_dedup_keys(it: Any) -> list[tuple[str, str, str, str]]:
    if not isinstance(it, Mapping):
        return [("", "", "", str(it).strip())]
    s, msg = _d.sval, _d.sval(it, "message")
    sec, idx, tgt = (
        s(it, "where_section"),
        "" if it.get("where_index") is None else str(it.get("where_index")),
        s(it, "target_id"),
    )
    if not sec and (w := s(it, "where")):
        p_sec, p_idx, p_tgt = _parse_legacy_where(w)
        sec, idx, tgt = p_sec or w, idx or p_idx, tgt or p_tgt
    keys = [(sec, idx, tgt, msg)]
    code = s(it, "code") or s(it, "rule")
    path_t = tgt or s(it, "path")
    if code and path_t:
        keys.append(("rule", code, path_t, msg))
    return keys


def _append_unique(item: Any, out: list[Any], seen: set[tuple[str, str, str, str]]) -> bool:
    ks = _prob_dedup_keys(item)
    if any(k in seen for k in ks):
        return False
    seen.update(ks)
    out.append(item)
    return True


def extract_reply_problems(reply: Mapping[str, Any]) -> list[Any]:
    """Extract and deduplicate non-reportOnly problems from a write_handoff reply."""
    ro_vs = [v for v in _d.as_maps(reply.get("violations")) if v.get("reportOnly")]
    ro_keys = {(_d.sval(v, "rule"), _d.sval(v, "path")) for v in ro_vs}
    ro_flds = {(_d.sval(v, "rule"), _d.sval(v, "field"), _d.sval(v, "message")) for v in ro_vs}
    out: list[Any] = []
    seen: set[tuple[str, str, str, str]] = set()
    vp_rule_fields: set[tuple[str, str, str]] = set()
    for vp in _d.as_maps(reply.get("validationProblems")):
        code, fld, msg = _d.sval(vp, "code"), _d.sval(vp, "where_field"), _d.sval(vp, "message")
        if (code, _d.sval(vp, "target_id")) in ro_keys or (
            vp.get("where_index") is None and (code, fld, msg) in ro_flds
        ):
            continue
        if _append_unique(vp, out, seen) and vp.get("where_index") is None and code and fld:
            vp_rule_fields.add((code, fld, msg))
    for it in reply.get("problems") or ():
        if it is not None and not (isinstance(it, Mapping) and it.get("reportOnly")):
            _append_unique(it, out, seen)
    for v in reply.get("violations") or ():
        if v is None or (isinstance(v, Mapping) and v.get("reportOnly")):
            continue
        if (
            isinstance(v, Mapping)
            and (_d.sval(v, "rule"), _d.sval(v, "field"), _d.sval(v, "message")) in vp_rule_fields
        ):
            continue
        _append_unique(v, out, seen)
    return out


def _norm_rel(raw: str) -> str:
    return raw.strip().lstrip("/")


def _extract_id_list(rows: Any) -> list[str]:
    out: list[str] = []
    for raw in rows or ():
        if isinstance(raw, Mapping):
            if eid := _d.sval(raw, "id") or _d.sval(raw, "entryId"):
                out.append(eid)
        elif isinstance(raw, str) and (eid := raw.strip()):
            out.append(eid)
    return out


def extract_bundle_cover_maps(
    bundle: Mapping[str, Any] | None,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Extract sorted owned entry IDs and canonical required cover IDs per ``INV-*`` from a bundle."""
    owned: dict[str, set[str]] = {}
    required: dict[str, set[str]] = {}
    if not isinstance(bundle, Mapping):
        return {}, {}
    for li in _d.as_maps(bundle.get("linkedItems")):
        iid = _d.sval(li, "invariantId")
        if not iid.startswith("INV-"):
            continue
        anchors = _d.as_maps(li.get("anchors"))
        kind = li.get("worklistItemKind") or "touched_invariant"
        owned.setdefault(iid, set()).update(_extract_id_list(anchors))
        if req := _cl.required_cover_ids(kind, anchors):
            required.setdefault(iid, set()).update(req)
    for wl in _d.as_maps(_d.as_map(bundle.get("obligations")).get("worklistItems")):
        iid = _d.sval(wl, "subject")
        if not iid.startswith("INV-"):
            continue
        kind = wl.get("kind")
        facts = _d.as_map(wl.get("facts"))
        ents = _d.as_maps(facts.get("entries") or facts.get("covers"))
        owned.setdefault(iid, set()).update(_extract_id_list(ents))
        if kind in ("touched_invariant", "stale_invariant") and (
            req := _cl.required_cover_ids(kind, ents)
        ):
            required.setdefault(iid, set()).update(req)
    return (
        {k: sorted(v) for k, v in sorted(owned.items())},
        {k: sorted(v) for k, v in sorted(required.items()) if v},
    )


def merge_checkpoint_cover_maps(
    s2: Any, bundle: Mapping[str, Any] | None
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Combine Stage 2 persisted cover maps with live bundle maps for checkpoint persistence."""
    b_owned, b_req = extract_bundle_cover_maps(bundle)
    owned: dict[str, set[str]] = {k: set(v) for k, v in b_owned.items()}
    required: dict[str, set[str]] = {k: set(v) for k, v in b_req.items()}
    for k, vals in (getattr(s2, "owned_entry_ids_by_inv", None) or {}).items():
        if isinstance(k, str) and k.startswith("INV-"):
            owned.setdefault(k, set()).update(
                str(v).strip() for v in (vals or ()) if str(v).strip()
            )
    for k, vals in (getattr(s2, "required_cover_ids_by_inv", None) or {}).items():
        if isinstance(k, str) and k.startswith("INV-"):
            req_vals = {str(v).strip() for v in (vals or ()) if str(v).strip()}
            if req_vals:
                required.setdefault(k, set()).update(req_vals)
    return (
        {k: sorted(v) for k, v in sorted(owned.items())},
        {k: sorted(v) for k, v in sorted(required.items()) if v},
    )


def _stored_base_paths(stored_base: Mapping[str, Any] | None) -> set[str]:
    paths: set[str] = set()
    base = _d.as_map(stored_base)
    for key in ("realizedIn", "proofs"):
        for item in base.get(key) or ():
            if isinstance(item, str) and "::" in item:
                if p := _norm_rel(item.partition("::")[0]):
                    paths.add(p)
            elif isinstance(item, Mapping):
                for raw in (
                    _d.sval(item, "path"),
                    _d.sval(_d.as_map(item.get("anchor")), "path"),
                ):
                    if p := _norm_rel(raw):
                        paths.add(p)
                if (
                    (test := _d.sval(item, "test"))
                    and "::" in test
                    and (p := _norm_rel(test.partition("::")[0]))
                ):
                    paths.add(p)
    return paths


def draft_entry_paths_for_subject(inv_id: str, entries: Sequence[Mapping[str, Any]]) -> set[str]:
    """Collect normalized target and proof file paths from retained draft entries for ``inv_id``."""
    paths: set[str] = set()
    for entry in entries:
        if _d.sval(entry, "invariant_id") != inv_id:
            continue
        for tgt in _d.as_maps(entry.get("target")):
            if p := _norm_rel(_d.sval(tgt, "path")):
                paths.add(p)
        for prf in _d.as_maps(entry.get("proofs")):
            raw_test = prf.get("test")
            if isinstance(raw_test, str) and "::" in raw_test:
                if p := _norm_rel(raw_test.partition("::")[0]):
                    paths.add(p)
            elif isinstance(raw_test, Mapping) and (p := _norm_rel(_d.sval(raw_test, "path"))):
                paths.add(p)
    return paths


def _confined_sidecar_path(onb_root: Path, raw_p: str) -> Path | None:
    rel = raw_p.strip()
    if not rel or rel.startswith("/") or "\x00" in rel or "\\" in rel:
        return None
    parts = rel.split("/")
    if any(seg in ("", ".", "..") for seg in parts):
        return None
    cur = onb_root
    for seg in (*parts[:-1], f"{parts[-1]}.json"):
        cur = cur / seg
        if cur.is_symlink():
            return None
    try:
        resolved = cur.resolve(strict=True)
        resolved.relative_to(onb_root)
    except (OSError, ValueError):
        return None
    return resolved if resolved.is_file() else None


def _scan_sidecars_by_invariant(
    memory_root: Path, candidate_paths: Iterable[str]
) -> dict[str, frozenset[str]]:
    """Scan each confined candidate scratch sidecar at most once, indexing owned IDs by invariant."""
    onb_dir = memory_root / "onboarding"
    if onb_dir.is_symlink() or not onb_dir.is_dir():
        return {}
    try:
        onb_root = onb_dir.resolve(strict=True)
    except OSError:
        return {}
    by_inv: dict[str, set[str]] = {}
    for raw_p in sorted({p.strip() for p in candidate_paths if p and p.strip()}):
        sc = _confined_sidecar_path(onb_root, raw_p)
        if sc is None:
            continue
        doc = _d.read_json_dict(sc)
        for key in ("realizes", "proves"):
            for entry in _d.as_maps(doc.get(key)):
                if (iid := _d.sval(entry, "invariant")) and (eid := _d.sval(entry, "id")):
                    by_inv.setdefault(iid, set()).add(eid)
    return {k: frozenset(v) for k, v in by_inv.items()}


def sidecar_owned_entry_ids(
    memory_root: Path, inv_id: str, candidate_paths: Iterable[str]
) -> frozenset[str]:
    """Load stored realization/proof IDs owned by ``inv_id`` from confined scratch sidecars."""
    if not inv_id:
        return frozenset()
    return _scan_sidecars_by_invariant(memory_root, candidate_paths).get(inv_id, frozenset())


def _resolve_with_maps(
    ctx: Stage3Inputs,
    inv_id: str,
    stored_base: Mapping[str, Any] | None,
    cmaps: _CoverMaps,
) -> SubjectCoverEvidence:
    b_owned, b_req = cmaps.owned_by_inv, cmaps.required_by_inv
    s2_owned: Mapping[str, Sequence[str]] = (
        getattr(ctx.stage2, "owned_entry_ids_by_inv", None) or {}
    )
    s2_req: Mapping[str, Sequence[str]] = (
        getattr(ctx.stage2, "required_cover_ids_by_inv", None) or {}
    )
    if cmaps.sidecar_by_inv is not None:
        sc_owned = cmaps.sidecar_by_inv.get(inv_id, frozenset())
    else:
        cand_paths = (
            set(ctx.stage2.linked_paths_by_inv.get(inv_id, ()))
            | _stored_base_paths(stored_base)
            | set(ctx.stage0.changed_files)
        )
        sc_owned = sidecar_owned_entry_ids(ctx.cfg.memory_root, inv_id, cand_paths)
    ex_ho = owned_handoff_handles_for_subject(inv_id, ctx.draft.entries, require_sidecar=True)
    owned = (
        set(b_owned.get(inv_id, ())) | set(s2_owned.get(inv_id, ())) | set(sc_owned)
    ) - cmaps.draft_entry_ids
    req = tuple(
        sorted((set(b_req.get(inv_id, ())) | set(s2_req.get(inv_id, ()))) - cmaps.draft_entry_ids)
    )
    return SubjectCoverEvidence(frozenset(owned), req, ex_ho)


def resolve_subject_cover_evidence(
    ctx: Stage3Inputs,
    inv_id: str,
    stored_base: Mapping[str, Any] | None = None,
) -> SubjectCoverEvidence:
    """Resolve authoritative owned entry IDs, required cover IDs, and sidecar handoff handles."""
    bundle = ctx.stage1.post_stage1_bundle or ctx.stage0.bundle
    b_owned, b_req = extract_bundle_cover_maps(bundle)
    draft_ids = frozenset(k for e in ctx.draft.entries if (k := _d.sval(e, "id")))
    return _resolve_with_maps(
        ctx, inv_id, stored_base, _CoverMaps(bundle, b_owned, b_req, draft_ids)
    )


def collect_stage3_owned_map(
    ctx: Stage3Inputs, patch: Mapping[str, Any] | None = None
) -> dict[str, frozenset[str]]:
    """Build the shared authoritative per-subject ownership map for Stage 3 patch validation."""
    bundle = ctx.stage1.post_stage1_bundle or ctx.stage0.bundle
    b_owned, b_req = extract_bundle_cover_maps(bundle)
    s2_owned: Mapping[str, Sequence[str]] = (
        getattr(ctx.stage2, "owned_entry_ids_by_inv", None) or {}
    )
    draft_ids = frozenset(k for e in ctx.draft.entries if (k := _d.sval(e, "id")))
    subjects = set(b_owned) | set(s2_owned) | set(ctx.stage2.linked_paths_by_inv)
    subjects.update(s for h in ctx.draft.history if (s := _d.sval(h, "subject")).startswith("INV-"))
    if patch is not None:
        subjects.update(
            s
            for h in _d.as_maps(patch.get("upsert_history"))
            if (s := _d.sval(h, "subject")).startswith("INV-")
        )
    bases: dict[str, Mapping[str, Any] | None] = {}
    all_paths = set(ctx.stage0.changed_files)
    for subj in subjects:
        base = ctx.stage2.stored_base_by_id.get(subj) or _d.load_stored_record(
            ctx.cfg.memory_root, subj
        )
        bases[subj] = base
        all_paths.update(ctx.stage2.linked_paths_by_inv.get(subj, ()))
        all_paths.update(_stored_base_paths(base))
    sc_index = _scan_sidecars_by_invariant(ctx.cfg.memory_root, all_paths)
    cmaps = _CoverMaps(bundle, b_owned, b_req, draft_ids, sc_index)
    out: dict[str, frozenset[str]] = {}
    for subj in sorted(subjects):
        ev = _resolve_with_maps(ctx, subj, bases.get(subj), cmaps)
        if ev.owned_entry_ids:
            out[subj] = ev.owned_entry_ids
    return out
