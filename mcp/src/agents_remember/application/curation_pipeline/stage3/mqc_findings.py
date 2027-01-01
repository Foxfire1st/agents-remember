"""Zero-regex structured MQC finding and open-worklist extraction helpers (0 re, 0 writes)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from agents_remember.application.curation_pipeline.backends.token_gate import count_tokens
from agents_remember.application.knowledge_gate.gate import ITEM_OPEN
from agents_remember.application.knowledge_worklist.registry import ITEM_KINDS
from agents_remember.application.memory_quality import answer as _mq_ans

from .. import config as _cfg
from .. import draft as _d
from ..prompts import build_stage3_repair_prompt, compact_json, sanitize_prompt_value
from . import rejudge_context as _rctx
from .sidecar_index import (
    CommittedSidecarIndex,
    _extract_finding_targets,
    _extract_one_finding_targets,
    _iter_confined_sidecar_files,
    _norm_sidecar_src,
    _scan_onboarding_sidecars,
    build_committed_sidecar_index,
    entry_id_from_where,
    load_affected_sidecar_entries,
    record_id_from_knowledge_path,
    scan_owned_entries_by_invariant,
    validate_candidate_sidecars,
)

__all__ = [
    "CommittedSidecarIndex",
    "_dedup_key",
    "_extract_finding_targets",
    "_extract_one_finding_targets",
    "_iter_confined_sidecar_files",
    "_norm_sidecar_src",
    "_scan_onboarding_sidecars",
    "build_committed_sidecar_index",
    "build_mqc_repair_payload",
    "entry_id_from_where",
    "extract_open_worklist_items",
    "extract_structured_mqc_findings",
    "load_affected_sidecar_entries",
    "record_id_from_knowledge_path",
    "refusal_overhead_tokens",
    "render_stage3_repair_prompt_fitted",
    "scan_owned_entries_by_invariant",
    "typed_record_ids",
    "validate_candidate_sidecars",
]


def _dedup_key(it: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    s = _d.sval
    doc = s(it, "document") or s(it, "path") or s(it, "subject")
    iid = s(it, "itemId") or s(it, "item") or s(it, "target_id") or s(it, "id")
    msg = s(it, "reason") or s(it, "message") or s(it, "id")
    return (s(it, "check"), doc, s(it, "code"), iid, msg)


def _proj(e: Any) -> _d.Row:
    out: _d.Row = _mq_ans.project_quality_finding(e)
    if isinstance(e, Mapping) and (raw := _d.sval(e, "item")):
        out.setdefault("item", raw)
    return out


def _gate_open_ids(findings: Sequence[Mapping[str, Any]], mqc: Mapping[str, Any]) -> set[str]:
    src = (*(mqc.get("validationProblems") or ()), *findings)
    return {
        v
        for it in src
        if isinstance(it, Mapping)
        for k in ("item", "itemId", "target_id")
        if (v := _d.sval(it, k))
    }


def _is_advisory(it: Mapping[str, Any]) -> bool:
    return (s := ITEM_KINDS.get(_d.sval(it, "kind"))) is not None and s.advisory


def _is_open_non_adv(it: Mapping[str, Any]) -> bool:
    if _is_advisory(it):
        return False
    v = (_d.sval(it, "verdict") or _d.sval(it, "state")).lower()
    return v not in ("satisfied", "closed", "pass") and (
        v in ("open", "undecided") or not it.get("satisfiedBy")
    )


def extract_open_worklist_items(
    mqc: Mapping[str, Any], *, primary_findings: Sequence[Mapping[str, Any]] | None = None
) -> list[_d.Row]:
    gate = _d.as_map(mqc.get("knowledgeGate") or mqc.get("knowledgeGateSummary"))
    if _d.sval(gate, "state").lower() == "pass":
        return []
    if not gate and "repairFindings" in mqc and not mqc.get("repairFindings"):
        return []
    if "openItemCount" in gate and not int(gate.get("openItemCount") or 0):
        return []
    wl = _d.as_map(mqc.get("knowledgeWorklist"))
    wp = wl.get("path") or gate.get("worklistPath")
    if isinstance(wl.get("items"), list):
        raw = _d.as_maps(wl["items"])
    elif isinstance(wp, str) and wp.strip():
        raw = _d.as_maps(_d.read_json_dict(Path(wp)).get("items"))
    else:
        return []
    gids = _gate_open_ids(primary_findings or (), mqc)
    matched = [it for it in raw if _d.sval(it, "id") in gids and not _is_advisory(it)]
    if not (matched and int(gate.get("openItemCount") or 0) <= len(matched)):
        seen = {k for it in matched if (k := _d.sval(it, "id"))}
        matched.extend(
            it
            for it in raw
            if (not (i := _d.sval(it, "id")) or i not in seen) and _is_open_non_adv(it)
        )
    ks = ("kind", "id", "subject", "facts")
    return [
        {"check": "knowledge-worklist", "code": ITEM_OPEN, **{k: it.get(k) for k in ks}}
        for it in matched
    ]


def extract_structured_mqc_findings(mqc: Mapping[str, Any]) -> list[_d.Row]:
    raw = [_proj(e) for e in _d.as_maps(mqc.get("repairFindings"))]
    raw += [
        _mq_ans.project_missing_onboarding(r) for r in _d.as_maps(mqc.get("missingOnboardingRows"))
    ]
    raw += [_mq_ans.project_stale_route_index(p) for p in (mqc.get("staleRouteIndexes") or ())]
    if not raw and isinstance(checks := mqc.get("checks"), Mapping):
        raw = [
            _proj({"check": str(k), **f})
            for k, v in checks.items()
            if isinstance(v, Mapping)
            for f in _d.as_maps(v.get("findings"))
        ]
    if not raw:
        raw = [_proj(e) for e in (mqc.get("blocking") or mqc.get("problems") or ())]
    findings = list({_dedup_key(it): it for it in raw}.values())
    if not (open_it := extract_open_worklist_items(mqc, primary_findings=findings)):
        return findings
    gids, by_id = (
        _gate_open_ids(findings, mqc),
        {k: it for it in open_it if (k := _d.sval(it, "id"))},
    )
    exp: list[_d.Row] = []
    for it in findings:
        iid = _d.sval(it, "itemId") or _d.sval(it, "item") or _d.sval(it, "target_id")
        if iid in by_id:
            exp.append({**it, **{k: by_id[iid].get(k) for k in ("kind", "subject", "facts")}})
        elif _d.sval(it, "reason").endswith("..."):
            exp.append({**it, "openWorklistItems": open_it})
        else:
            exp.append(it)
    seen: set[tuple[str, str, str, str, str]] = {_dedup_key(i) for i in exp}
    for oi in open_it:
        iid = _d.sval(oi, "id")
        if (not iid or iid not in gids) and (dk := _dedup_key(oi)) not in seen:
            seen.add(dk)
            exp.append(oi)
    return exp


def build_mqc_repair_payload(
    leaf_id: str,
    problems: Sequence[Any],
    affected: _d.Row,
    prior_refusals: Sequence[Any] = (),
) -> _d.Row:
    """Assemble the MQC repair prompt payload including optional prior write refusals."""
    pay: _d.Row = {
        "context": {"leaf_id": leaf_id},
        "problems": list(problems),
        "affected": affected,
    }
    if prior_refusals:
        pay["previous_write_refusals"] = list(prior_refusals[-8:])
    return pay


def refusal_overhead_tokens(prior_refusals: Sequence[Any], strip_roots: Sequence[str] = ()) -> int:
    """Return exact token cost of ``previous_write_refusals`` carried into MQC repair prompts."""
    if not prior_refusals:
        return 0
    raw = sanitize_prompt_value(
        {"previous_write_refusals": list(prior_refusals[-8:])}, strip_roots=strip_roots
    )
    return count_tokens(compact_json(raw))


def typed_record_ids(findings: Sequence[Any]) -> set[str]:
    """Extract canonical typed record IDs from structured findings and knowledge file paths."""
    pfxs = tuple(f"{p}-" for p in _d.RECORD_SUBDIR_BY_PREFIX)
    id_keys = (
        "target_id",
        "subject",
        "item",
        "itemId",
        "id",
        "invariant",
        "invariantId",
        "family",
        "familyId",
        "record",
        "recordId",
    )
    out: set[str] = set()
    for f in _d.as_maps(findings):
        for src in (f, _d.as_map(f.get("facts"))):
            for k in id_keys:
                if (v := _d.sval(src, k)).startswith(pfxs):
                    out.add(v.partition("#")[0])
            for pk in ("document", "path"):
                if rid := record_id_from_knowledge_path(_d.sval(src, pk)):
                    out.add(rid)
    return out


def render_stage3_repair_prompt_fitted(
    client: Any,
    strip_roots: Sequence[str],
    meta: tuple[str, int, str],
    payload: _d.Row,
) -> str:
    """Render a Stage 3 repair prompt, fitting optional attempt feedback to ``prompt_budget``."""
    lbl, rn, phase = meta
    budget = int(getattr(client, "prompt_budget", 0) or 0)
    sys_tok = count_tokens(str(getattr(client, "system_prompt", "") or ""))
    fb_key = (
        "previous_write_refusals"
        if payload.get("previous_write_refusals")
        else "previous_patch_errors"
        if payload.get("previous_patch_errors")
        else ""
    )
    if not fb_key:
        pr = build_stage3_repair_prompt(
            stage_label=lbl, round_num=rn, payload=payload, strip_roots=strip_roots
        )
        if budget > 0 and sys_tok + count_tokens(pr) > budget:
            raise _cfg.HarnessAbort(
                _cfg.StopReason.SLICE_OVERFLOW,
                f"{phase}: prompt requires {sys_tok + count_tokens(pr)} tokens, exceeding {budget}",
                overflow_kind="prompt_budget",
            )
        return pr
    base = {k: v for k, v in payload.items() if k != fb_key}
    fb_items = list(payload.get(fb_key) or ())
    return _rctx.fit_feedback_list_to_budget(
        lambda fb: build_stage3_repair_prompt(
            stage_label=lbl,
            round_num=rn,
            payload={**base, **({fb_key: fb} if fb else {})},
            strip_roots=strip_roots,
        ),
        fb_items,
        sys_tok=sys_tok,
        budget=budget,
        label=phase,
    )
