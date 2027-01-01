"""Authoritative per-subject Stage 3 cover ownership, required covers, and draft diff paths (0 re)."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agents_remember.application.curation_pipeline.backends.token_gate import count_tokens

from .. import batching as _b
from .. import bundle_gate as _bg
from .. import config as _cfg
from .. import draft as _d
from ..prompts import compact_json
from ..stage2 import closure as _cl
from ..stage2.dtos import owned_handoff_handles_for_subject
from .sidecar_index import (
    CommittedSidecarIndex,
    scan_owned_entries_by_invariant,
    validate_candidate_sidecars,
)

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
        owned.setdefault(iid, set()).update(
            [*_extract_id_list(anchors), *_bg.knowledge_change_anchor_ids(li)]
        )
        if req := _cl.required_cover_ids(kind, anchors, facts=li):
            required.setdefault(iid, set()).update(req)
    for wl in _d.as_maps(_d.as_map(bundle.get("obligations")).get("worklistItems")):
        iid = _d.sval(wl, "subject")
        if not iid.startswith("INV-"):
            continue
        kind = wl.get("kind")
        facts = _d.as_map(wl.get("facts"))
        ents = _d.as_maps(facts.get("entries") or facts.get("covers"))
        owned.setdefault(iid, set()).update(
            [*_extract_id_list(ents), *_bg.knowledge_change_anchor_ids(facts)]
        )
        if kind in ("touched_invariant", "stale_invariant") and (
            req := _cl.required_cover_ids(kind, ents, facts=facts)
        ):
            required.setdefault(iid, set()).update(req)
    return (
        {k: sorted(v) for k, v in sorted(owned.items())},
        {k: sorted(v) for k, v in sorted(required.items()) if v},
    )


def _merge_inv_str_map(dest: dict[str, set[str]], raw: Any, *, drop_empty: bool = False) -> None:
    for k, vals in (raw or {}).items():
        if isinstance(k, str) and k.startswith("INV-"):
            cleaned = {str(v).strip() for v in (vals or ()) if str(v).strip()}
            if cleaned or not drop_empty:
                dest.setdefault(k, set()).update(cleaned)


def merge_checkpoint_cover_maps(
    s2: Any,
    bundle: Mapping[str, Any] | None,
    *,
    memory_root: Path | None = None,
    sidecar_index: CommittedSidecarIndex | None = None,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Combine Stage 2 persisted cover maps with live bundle maps for checkpoint persistence."""
    b_owned, b_req = extract_bundle_cover_maps(bundle)
    owned: dict[str, set[str]] = {k: set(v) for k, v in b_owned.items()}
    required: dict[str, set[str]] = {k: set(v) for k, v in b_req.items()}
    _merge_inv_str_map(owned, getattr(s2, "owned_entry_ids_by_inv", None))
    scan_invs = set(owned) | {
        k
        for attr in ("invariant_outcomes", "stored_base_by_id")
        for k in (getattr(s2, attr, None) or ())
        if isinstance(k, str) and k.startswith("INV-")
    }
    if memory_root is not None and scan_invs:
        for k, sc_ids in scan_owned_entries_by_invariant(
            memory_root, scan_invs, sidecar_index=sidecar_index
        ).items():
            if sc_ids:
                owned.setdefault(k, set()).update(sc_ids)
    _merge_inv_str_map(required, getattr(s2, "required_cover_ids_by_inv", None), drop_empty=True)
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


def sidecar_owned_entry_ids(
    memory_root: Path,
    inv_id: str,
    candidate_paths: Iterable[str],
    *,
    sidecar_index: CommittedSidecarIndex | None = None,
) -> frozenset[str]:
    """Load stored realization/proof IDs owned by ``inv_id`` from confined scratch sidecars."""
    if not inv_id:
        return frozenset()
    return scan_owned_entries_by_invariant(
        memory_root, (inv_id,), candidate_paths, sidecar_index=sidecar_index
    ).get(inv_id, frozenset())


def _ctx_sidecar_index(ctx: Any) -> CommittedSidecarIndex | None:
    getter = getattr(ctx, "get_sidecar_index", None)
    return getter() if callable(getter) else None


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
        sc_owned = sidecar_owned_entry_ids(
            ctx.cfg.memory_root, inv_id, cand_paths, sidecar_index=_ctx_sidecar_index(ctx)
        )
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
    cached = _ctx_sidecar_index(ctx)
    if cached is not None and cached.complete:
        validate_candidate_sidecars(ctx.cfg.memory_root, all_paths)
        sc_index = {s: ids for s in subjects if (ids := cached.owned_ids_for(s))}
    else:
        sc_index = scan_owned_entries_by_invariant(ctx.cfg.memory_root, subjects, all_paths)
    cmaps = _CoverMaps(bundle, b_owned, b_req, draft_ids, sc_index)
    out: dict[str, frozenset[str]] = {}
    for subj in sorted(subjects):
        ev = _resolve_with_maps(ctx, subj, bases.get(subj), cmaps)
        if ev.owned_entry_ids:
            out[subj] = ev.owned_entry_ids
    return out


@dataclass(frozen=True, slots=True)
class PackedBatchSpec:
    """Prompt-budget and rendering specification for Stage 3 packed batch execution."""

    shell: str
    out_tokens: int
    phase: str
    prefix: str
    render_item: Callable[[_d.Row], str] = compact_json
    render_batch: Callable[[list[_d.Row]], str] | None = None
    extra_overhead: Callable[[], int] | None = None


def _coerce_packed_spec(cfg: PackedBatchSpec | tuple[str, int, str, str]) -> PackedBatchSpec:
    return cfg if isinstance(cfg, PackedBatchSpec) else PackedBatchSpec(*cfg)


def pack_exact_batches(
    items: Sequence[_d.Row],
    pack_spec: PackedBatchSpec,
    dual_spec: _b.DualBoundSpec,
    sys_tok: int,
) -> list[list[_d.Row]]:
    """Pack items in O(N) using per-item estimates, then verify each batch's real prompt size."""
    if not items:
        return []
    assert pack_spec.render_batch is not None
    render_batch = pack_spec.render_batch
    count_cap = min(
        max(1, dual_spec.max_items_per_batch),
        _b.max_items_by_output_budget(dual_spec.max_output_tokens, dual_spec.est_output_per_item),
    )
    budget = dual_spec.prompt_budget
    room = budget - dual_spec.overhead_tokens
    item_toks = [count_tokens(pack_spec.render_item(it)) for it in items]
    raw_batches: list[list[_d.Row]] = []
    cur: list[_d.Row] = []
    cur_tok = 0
    for it, tok in zip(items, item_toks, strict=True):
        if cur and (len(cur) >= count_cap or cur_tok + tok > room):
            raw_batches.append(cur)
            cur = [it]
            cur_tok = tok
        else:
            cur.append(it)
            cur_tok += tok
    if cur:
        raw_batches.append(cur)
    verified: list[list[_d.Row]] = []
    queue = list(raw_batches)
    while queue:
        batch = queue.pop(0)
        actual = sys_tok + count_tokens(render_batch(batch))
        if actual <= budget:
            verified.append(batch)
        elif len(batch) == 1:
            raise _cfg.HarnessAbort(
                _cfg.StopReason.SLICE_OVERFLOW,
                f"{dual_spec.label}: single item prompt requires {actual} tokens, "
                f"exceeding prompt_budget {budget} (system={sys_tok})",
                overflow_kind="prompt_budget",
            )
        else:
            mid = len(batch) // 2
            queue[0:0] = [batch[:mid], batch[mid:]]
    return verified


def run_packed_batches_impl(
    client: _b.BatchModelClient,
    items: list[_d.Row],
    cfg: PackedBatchSpec | tuple[str, int, str, str],
    run_batch: Callable[[list[_d.Row], str], None],
    after_batch: Callable[[], None] | None = None,
) -> None:
    """Pack and run Stage 3 batches with exact prompt budgeting and dynamic overhead repacking."""
    ps = _coerce_packed_spec(cfg)
    sys_tok = count_tokens(str(getattr(client, "system_prompt", "") or ""))
    shell_tok = count_tokens(ps.shell)
    cap = max(1, client.max_items_per_batch)
    tel = getattr(client, "telemetry", None) or _b.BatchRunTelemetry()

    def _pack(rem: Sequence[_d.Row], extra: int) -> list[list[_d.Row]]:
        overhead = sys_tok + shell_tok + extra + (0 if ps.render_batch is not None else 256)
        dual = _b.DualBoundSpec(
            client.prompt_budget, overhead, client.default_max_tokens, ps.out_tokens, cap, ps.phase
        )
        if ps.render_batch is not None:
            return pack_exact_batches(rem, ps, dual, sys_tok)
        return _b.pack_batches(rem, render_item=ps.render_item, spec=dual)

    last_extra = ps.extra_overhead() if ps.extra_overhead is not None else 0
    queue = _pack(items, last_extra)
    idx = 0
    while queue:
        cur_extra = ps.extra_overhead() if ps.extra_overhead is not None else 0
        if ps.render_batch is not None:
            if sys_tok + count_tokens(ps.render_batch(queue[0])) > client.prompt_budget:
                last_extra = max(last_extra, cur_extra)
                queue = _pack([it for grp in queue for it in grp], last_extra)
        elif cur_extra > last_extra:
            last_extra = cur_extra
            queue = _pack([it for grp in queue for it in grp], last_extra)
        idx += 1
        total = idx + len(queue) - 1
        batch = queue.pop(0)
        lbl = f"{ps.prefix}{idx}_of_{total}"
        _b.run_halving_batches(batch, run_batch, telemetry=tel, label_prefix=lbl)
        if after_batch is not None:
            after_batch()


def _trim_single_feedback(
    render: Callable[[list[Any]], str],
    item: Any,
    *,
    sys_tok: int,
    budget: int,
) -> str | None:
    text = item if isinstance(item, str) else compact_json(item)
    lo, hi, best = 1, len(text), None
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = render([f"{text[:mid]}..."])
        if sys_tok + count_tokens(cand) <= budget:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def fit_feedback_list_to_budget(
    render: Callable[[list[Any]], str],
    feedback: Sequence[Any],
    *,
    sys_tok: int,
    budget: int,
    label: str,
) -> str:
    """Render an attempt prompt fitting optional feedback within ``budget``, or fail closed."""
    items = list(feedback)
    prompt = render(items)
    if budget <= 0 or sys_tok + count_tokens(prompt) <= budget:
        return prompt
    while len(items) > 1:
        items = items[1:]
        prompt = render(items)
        if sys_tok + count_tokens(prompt) <= budget:
            return prompt
    if items and (
        trimmed := _trim_single_feedback(render, items[-1], sys_tok=sys_tok, budget=budget)
    ):
        return trimmed
    base_prompt = render([])
    if sys_tok + count_tokens(base_prompt) <= budget:
        return base_prompt
    actual = sys_tok + count_tokens(base_prompt)
    raise _cfg.HarnessAbort(
        _cfg.StopReason.SLICE_OVERFLOW,
        f"{label}: prompt requires {actual} tokens, exceeding prompt_budget {budget} "
        f"(system={sys_tok})",
        overflow_kind="prompt_budget",
    )
