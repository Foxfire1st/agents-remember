"""Stage 2B: dual-bound reconciliation of families, dependent documents, and generic worklist items."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.application.knowledge_writer.handoff import read_locator
from agents_remember.application.knowledge_writer.stands_on_patch import parse_patch_target

from .alignments import sanitize_dependent_record, sanitize_record_for_store
from .assembler import CallOrigin, EmittedBatch, HandoffDraft, ProvenanceLedger, register_emitted
from .batching import (
    OUTPUT_TOKENS_DEPENDENT,
    OUTPUT_TOKENS_FAMILY,
    OUTPUT_TOKENS_GENERIC,
    BatchExecutionConfig,
    BatchModelClient,
    execute_batched_items,
)
from .config import HarnessAbort, PipelineConfig, StopReason
from .prompts import StagePromptContext, build_stage2b_prompt
from .stage0_prep import Stage0State
from .stage2_relations_validation import (
    _can_skip_deferred_unedited,
    _canonical_family_subject,
    _canonical_generic_subject,
    _is_membership_item_id,
    _stored_family_member_ids,
    _validate_dependent_reply,
    _validate_family_history_row,
    _validate_family_reply,
    _validate_generic_record_row,
    _validate_generic_reply,
    _validate_record_row_effect,
    _validate_stands_on_patch,
)

_STAGE2_GENERIC_SKIP = frozenset(
    {
        "onboarding_trace",
        "unexplained_file",
        "unexplained_hunk",
        "touched_invariant",
        "stale_invariant",
        "reached_family",
        "family_route_condition",
        "unassigned_invariant",
        "changed_document",
        "touched_stale_dependent",
    }
)


@dataclass(frozen=True, slots=True)
class Stage2BInputs:
    cfg: PipelineConfig
    stage0: Stage0State
    bundle: Mapping[str, Any]
    client: BatchModelClient
    draft: HandoffDraft
    provenance: ProvenanceLedger
    invariant_outcomes: Mapping[str, dict[str, Any]]
    same_file_flagged: set[str]
    family_outcomes: dict[str, dict[str, Any]]
    dependent_outcomes: dict[str, dict[str, Any]]
    generic_outcomes: dict[str, dict[str, Any]]

    @property
    def use_shared(self) -> bool:
        return bool(self.stage0.shared_prefix)

    @property
    def strip_roots(self) -> tuple[str, ...]:
        return (str(self.cfg.code_root), str(self.cfg.memory_root), str(self.cfg.out_dir))


def run_stage2b(ctx: Stage2BInputs) -> None:
    """Execute Stage 2B: families + spillover + new memberships, dependents, and generic items."""
    _run_families(ctx)
    _run_dependents(ctx)
    _run_generic(ctx)


def _build_family_history_rows(
    tid: str, disp: str, ans: Mapping[str, Any], provenance: ProvenanceLedger
) -> list[dict[str, Any]]:
    row = ans.get("history_row") if isinstance(ans.get("history_row"), dict) else None
    if row is None or (_is_membership_item_id(tid) and disp == "assigned"):
        return []
    fixed = {**row, "subject": _canonical_family_subject(tid, disp), "disposition": disp}
    if "because" in fixed and not fixed["because"]:
        fixed.pop("because")
    if disp == "changed" and not fixed.get("effect") and ans.get("effect"):
        fixed["effect"] = str(ans["effect"]).strip()
    elif disp != "changed" and "effect" in fixed:
        stripped = fixed.pop("effect")
        provenance.deterministic_alignments.append(
            {
                "kind": "strip_family_non_changed_effect",
                "subject": fixed["subject"],
                "disposition": disp,
                "stripped_effect": stripped,
            }
        )
    return [fixed]


def _run_families(ctx: Stage2BInputs) -> None:
    items = _build_family_batch(ctx)
    if not items:
        return
    prompt_ctx = StagePromptContext(
        leaf_id=ctx.stage0.leaf_id,
        task_doc_ref=ctx.stage0.task_doc_rel_str,
        strip_roots=ctx.strip_roots,
    )
    resolved = execute_batched_items(
        ctx.client,
        items,
        BatchExecutionConfig(
            phase="stage2b_families",
            build_prompt=lambda b: build_stage2b_prompt("families", b, prompt_ctx),
            est_output_per_item=OUTPUT_TOKENS_FAMILY,
            validate_item=_validate_family_reply,
            use_shared_prefix=ctx.use_shared,
        ),
    )
    for item, ans, call in resolved:
        tid = str(item.get("id") or "").strip()
        if not tid:
            raise HarnessAbort(StopReason.LLM_SCHEMA_INVALID, "family item has blank id/subject")
        disp = str(ans.get("disposition") or "no_impact").strip().lower()
        rows = _build_family_history_rows(tid, disp, ans, ctx.provenance)
        register_emitted(
            ctx.draft,
            ctx.provenance,
            EmittedBatch(
                records=[
                    sanitize_record_for_store(r, ctx.cfg.memory_root, default_kind="family")
                    for r in (ans.get("records") or ())
                    if isinstance(r, dict)
                ],
                history_rows=rows,
            ),
            CallOrigin(
                call.call_id,
                "stage2b_families",
                call.prompt_sha256,
                str(ans.get("reasoning") or ""),
            ),
        )
        ctx.family_outcomes[tid] = {"disposition": disp}


def _build_family_batch(ctx: Stage2BInputs) -> list[dict[str, Any]]:
    raw_cat = ctx.bundle.get("familyCatalog")
    fam_cat: Mapping[str, Any] = raw_cat if isinstance(raw_cat, Mapping) else {}
    families = _reached_families(ctx.bundle)
    spillover = _find_spillover_families(
        ctx.cfg.memory_root, set(ctx.invariant_outcomes) | ctx.same_file_flagged, set(families)
    )
    families.update(spillover)
    resolved_fams = {
        fid: dict(fam_cat.get(fid) or spillover.get(fid) or families.get(fid) or {"id": fid})
        for fid in sorted(families)
    }
    items: list[dict[str, Any]] = [
        {"id": fid, "family": fam, "invariant_outcomes": dict(ctx.invariant_outcomes)}
        for fid, fam in resolved_fams.items()
    ]
    candidate_families = [
        {
            "id": fid,
            "title": fam.get("title"),
            "guarantee": fam.get("guarantee"),
            "members": _stored_family_member_ids(fam),
        }
        for fid, fam in resolved_fams.items()
    ]
    items.extend(_membership_batch_items(ctx, candidate_families))
    return items


def _membership_batch_items(
    ctx: Stage2BInputs, candidate_families: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for entry in ctx.draft.entries:
        eid = str(entry.get("id") or "").strip()
        if eid and not entry.get("invariant_id") and str(entry.get("kind") or "clause") == "clause":
            hid = f"handoff:{eid}"
            seen_ids.add(hid)
            items.append(
                {
                    "id": hid,
                    "new_invariant_entry": entry,
                    "candidate_families": candidate_families,
                }
            )
    for wl_item in _unassigned_invariant_items(ctx.bundle):
        inv_id = str(wl_item.get("subject") or "").strip().removeprefix("membership:").strip()
        if inv_id and inv_id not in seen_ids:
            seen_ids.add(inv_id)
            items.append(
                {
                    "id": inv_id,
                    "unassigned_invariant": dict(wl_item),
                    "candidate_families": candidate_families,
                }
            )
    return items


def _unassigned_invariant_items(bundle: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw_obs = bundle.get("obligations")
    obligations: Mapping[str, Any] = raw_obs if isinstance(raw_obs, Mapping) else {}
    return [
        item
        for item in (obligations.get("worklistItems") or ())
        if isinstance(item, Mapping)
        and item.get("kind") == "unassigned_invariant"
        and not item.get("satisfiedBy")
    ]


def _load_existing_stands_on(memory_root: Path, dep_id: str) -> list[dict[str, Any]]:
    dep_dir = memory_root / "knowledge" / "dependents"
    if not dep_dir.is_dir():
        return []
    for candidate in sorted(dep_dir.glob(f"{dep_id}*.json")):
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(raw, Mapping) and str(raw.get("id") or "") == dep_id:
            out: list[dict[str, Any]] = []
            for link in raw.get("stands_on") or ():
                parsed, err = parse_patch_target(link, read_locator)
                if err is None and parsed is not None:
                    out.append(parsed.descriptor)
            return out
    return []


def _run_dependents(ctx: Stage2BInputs) -> None:
    targets = _collect_dependent_targets(ctx.bundle)
    if not targets:
        return
    by_id = {str(t["recordId"]): t for t in targets}
    items = [
        _dependent_batch_item(ctx.cfg.code_root, ctx.cfg.memory_root, ctx.stage0, t, ctx.use_shared)
        for t in targets
    ]
    prompt_ctx = StagePromptContext(
        leaf_id=ctx.stage0.leaf_id,
        task_doc_ref=ctx.stage0.task_doc_rel_str,
        strip_roots=ctx.strip_roots,
    )
    resolved = execute_batched_items(
        ctx.client,
        items,
        BatchExecutionConfig(
            phase="stage2b_dependents",
            build_prompt=lambda b: build_stage2b_prompt("dependents", b, prompt_ctx),
            est_output_per_item=OUTPUT_TOKENS_DEPENDENT,
            validate_item=lambda it, ans: _validate_dependent_reply(by_id, it, ans),
            use_shared_prefix=ctx.use_shared,
        ),
    )
    for item, ans, call in resolved:
        _apply_dependent_decision(
            ctx, by_id[str(item["id"])], bool(item["document_edited"]), ans, call
        )


def _dependent_batch_item(
    code_root: Path,
    memory_root: Path,
    stage0: Stage0State,
    target: dict[str, Any],
    use_shared: bool,
) -> dict[str, Any]:
    dep_id, doc = str(target["recordId"]), str(target.get("document") or "")
    edited = doc in stage0.file_diffs
    if edited and use_shared and doc in stage0.shared_diff_files:
        body = f"<see LEAF SHARED CONTEXT diff for {doc}>"
    elif edited:
        body = stage0.file_diffs[doc]
    else:
        p = code_root / doc
        body = (
            p.read_text(encoding="utf-8", errors="replace") if p.is_file() else f"<absent: {doc}>"
        )
    return {
        "id": dep_id,
        "dependent": target,
        "existing_stands_on": _load_existing_stands_on(memory_root, dep_id),
        "document_edited": edited,
        "document_body": body,
    }


def _resolve_dependent_action(
    target: Mapping[str, Any], edited: bool, ans: Mapping[str, Any]
) -> str:
    dep_id = str(target["recordId"])
    action = str(ans.get("action") or "confirm").strip()
    can_skip = _can_skip_deferred_unedited(target, edited)
    if can_skip and action == "confirm":
        action = "skip_deferred_unedited"
    if action == "skip_deferred_unedited" and not can_skip:
        raise HarnessAbort(
            StopReason.LLM_SCHEMA_INVALID,
            f"dependent {dep_id} cannot skip_deferred_unedited "
            f"(deferred={bool(target.get('deferred'))}, edited={edited})",
        )
    return action


def _apply_dependent_decision(
    ctx: Stage2BInputs,
    target: dict[str, Any],
    edited: bool,
    ans: Mapping[str, Any],
    call: Any,
) -> None:
    dep_id, doc = str(target["recordId"]), str(target.get("document") or "")
    action = _resolve_dependent_action(target, edited, ans)
    ctx.dependent_outcomes[dep_id] = {"action": action}
    if action == "skip_deferred_unedited":
        return
    raw_rec, raw_hist = ans.get("record"), ans.get("history_row")
    if not isinstance(raw_rec, dict) or not isinstance(raw_hist, dict):
        raise HarnessAbort(
            StopReason.LLM_SCHEMA_INVALID,
            f"dependent {dep_id} returned {action!r} without record and history_row",
        )
    rec = sanitize_dependent_record(
        raw_rec,
        dep_id,
        doc,
        leaf_id=ctx.stage0.leaf_id,
        unresolvable_links=list(target.get("unresolvableLinks") or ()),
    )
    hist = {**raw_hist, "subject": dep_id}
    if action == "confirm":
        hist.setdefault("disposition", "changed")
        fields = rec.setdefault("fields", {})
        if (
            edited
            and target.get("deferralIds")
            and isinstance(fields, dict)
            and not fields.get("resolveDeferrals")
            and not fields.get("redefer")
        ):
            fields["resolveDeferrals"] = list(target["deferralIds"])
    register_emitted(
        ctx.draft,
        ctx.provenance,
        EmittedBatch(records=[rec], history_rows=[hist]),
        CallOrigin(
            call.call_id, "stage2b_dependents", call.prompt_sha256, str(ans.get("reasoning") or "")
        ),
    )


def _collect_generic_items(ctx: Stage2BInputs) -> list[dict[str, Any]]:
    raw_obs = ctx.bundle.get("obligations")
    obligations: Mapping[str, Any] = raw_obs if isinstance(raw_obs, Mapping) else {}
    return [
        {
            "id": f"{raw.get('kind')}:{raw.get('subject')}",
            "item": raw,
            "record": _load_record(ctx.cfg.memory_root, raw),
        }
        for raw in (obligations.get("worklistItems") or ())
        if isinstance(raw, dict)
        and not raw.get("satisfiedBy")
        and str(raw.get("kind") or "") not in _STAGE2_GENERIC_SKIP
    ]


def _run_generic(ctx: Stage2BInputs) -> None:
    items = _collect_generic_items(ctx)
    if not items:
        return
    prompt_ctx = StagePromptContext(
        leaf_id=ctx.stage0.leaf_id,
        task_doc_ref=ctx.stage0.task_doc_rel_str,
        strip_roots=ctx.strip_roots,
        allow_developer_raise=ctx.cfg.allow_developer_raise,
    )
    resolved = execute_batched_items(
        ctx.client,
        items,
        BatchExecutionConfig(
            phase="stage2b_generic",
            build_prompt=lambda b: build_stage2b_prompt("generic_worklist", b, prompt_ctx),
            est_output_per_item=OUTPUT_TOKENS_GENERIC,
            validate_item=_validate_generic_reply,
            use_shared_prefix=ctx.use_shared,
        ),
    )
    for item, ans, call in resolved:
        raw_val = item.get("item")
        raw_item: Mapping[str, Any] = raw_val if isinstance(raw_val, Mapping) else {}
        allowed_subj = str(raw_item.get("subject") or "").strip()
        rows: list[dict[str, Any]] = []
        for raw_row in ans.get("history_rows") or ():
            if not isinstance(raw_row, dict):
                continue
            raw_subj = str(raw_row.get("subject") or "").strip()
            canon, normalized = _canonical_generic_subject(raw_subj, allowed_subj)
            if canon is None:
                continue
            if normalized:
                ctx.provenance.deterministic_alignments.append(
                    {
                        "kind": "generic_subject_prefix_normalized",
                        "item_id": str(item["id"]),
                        "raw_subject": raw_subj,
                        "normalized_subject": canon,
                    }
                )
            rows.append({**raw_row, "subject": canon})
        register_emitted(
            ctx.draft,
            ctx.provenance,
            EmittedBatch(
                entries=[e for e in (ans.get("entries") or ()) if isinstance(e, dict)],
                records=[
                    sanitize_record_for_store(r, ctx.cfg.memory_root)
                    for r in (ans.get("records") or ())
                    if isinstance(r, dict)
                ],
                history_rows=rows,
            ),
            CallOrigin(
                call.call_id, "stage2b_generic", call.prompt_sha256, str(ans.get("reasoning") or "")
            ),
        )
        ctx.generic_outcomes[str(item["id"])] = {"handled": True}


def _reached_families(bundle: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    raw_cat = bundle.get("familyCatalog")
    fam_cat: Mapping[str, Any] = raw_cat if isinstance(raw_cat, Mapping) else {}
    for fid, entry in fam_cat.items():
        if (
            isinstance(entry, Mapping)
            and str(fid).startswith("FAM-")
            and str(entry.get("status") or "").lower() != "retired"
        ):
            found[str(fid)] = dict(entry)
    raw_obs = bundle.get("obligations")
    obligations: Mapping[str, Any] = raw_obs if isinstance(raw_obs, Mapping) else {}
    for it in obligations.get("worklistItems") or ():
        if (
            isinstance(it, dict)
            and it.get("kind") in ("reached_family", "family_route_condition")
            and not it.get("satisfiedBy")
        ):
            subj = str(it.get("subject") or "").split("#", 1)[0]
            if subj.startswith("FAM-"):
                found.setdefault(subj, it)
    return found


def _find_spillover_families(
    memory_root: Path, emitted_invs: set[str], existing: set[str]
) -> dict[str, dict[str, Any]]:
    fam_dir = memory_root / "knowledge" / "families"
    if not emitted_invs or not fam_dir.is_dir():
        return {}
    found: dict[str, dict[str, Any]] = {}
    for fam_file in sorted(fam_dir.glob("FAM-*.json")):
        rec = _read_json(fam_file)
        if not rec or str(rec.get("status") or "").lower() == "retired":
            continue
        fid, members = str(rec.get("id") or ""), [str(m) for m in (rec.get("members") or ())]
        if fid and fid not in existing and (set(members) & emitted_invs):
            found[fid] = {
                "id": fid,
                "title": rec.get("title"),
                "guarantee": rec.get("guarantee"),
                "members": members,
                "routes": rec.get("routes") or [],
            }
    return found


def _collect_dependent_targets(bundle: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_obs = bundle.get("obligations")
    obligations: Mapping[str, Any] = raw_obs if isinstance(raw_obs, Mapping) else {}
    by_id: dict[str, dict[str, Any]] = {}
    _add_changed_doc_targets(obligations, by_id)
    _add_stale_dep_targets(obligations, by_id)
    return [by_id[k] for k in sorted(by_id)]


def _add_changed_doc_targets(
    obligations: Mapping[str, Any], by_id: dict[str, dict[str, Any]]
) -> None:
    for item in obligations.get("worklistItems") or ():
        if (
            not isinstance(item, dict)
            or item.get("kind") != "changed_document"
            or item.get("satisfiedBy")
        ):
            continue
        dep_id = str(item.get("subject") or "")
        if not dep_id:
            continue
        facts = item.get("facts") if isinstance(item.get("facts"), dict) else {}
        by_id[dep_id] = {
            "recordId": dep_id,
            "document": str(facts.get("document") or facts.get("recordedDocument") or ""),
            "blockingChangedDocument": True,
            "deferred": False,
            "deferralIds": [],
            "unresolvableLinks": [],
            "standsOnTargets": list(item.get("standsOnTargets") or ()),
        }


def _add_stale_dep_targets(
    obligations: Mapping[str, Any], by_id: dict[str, dict[str, Any]]
) -> None:
    for entry in obligations.get("touchedStaleDependents") or ():
        if not isinstance(entry, dict) or not (dep_id := str(entry.get("recordId") or "")):
            continue
        target = by_id.setdefault(
            dep_id,
            {
                "recordId": dep_id,
                "document": str(entry.get("document") or ""),
                "blockingChangedDocument": bool(entry.get("inChangedDocument")),
                "deferred": bool(entry.get("deferred")),
                "deferralIds": list(entry.get("deferralIds") or ()),
                "unresolvableLinks": list(entry.get("unresolvableLinks") or ()),
                "standsOnTargets": list(entry.get("standsOnTargets") or ()),
            },
        )
        if entry.get("unresolvableLinks"):
            target["unresolvableLinks"] = list(entry["unresolvableLinks"])
        if entry.get("deferralIds") and not target.get("deferralIds"):
            target["deferralIds"] = list(entry["deferralIds"])
        if entry.get("deferred"):
            target["deferred"] = True


def _load_record(memory_root: Path, item: Mapping[str, Any]) -> dict[str, Any] | None:
    raw_facts = item.get("facts")
    facts: Mapping[str, Any] = raw_facts if isinstance(raw_facts, Mapping) else {}
    rel = str(item.get("recordPath") or facts.get("recordPath") or "").strip()
    return _read_json(memory_root / rel) if rel else None


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return doc if isinstance(doc, dict) else None


__all__ = [
    "Stage2BInputs",
    "_stored_family_member_ids",
    "_validate_dependent_reply",
    "_validate_family_history_row",
    "_validate_family_reply",
    "_validate_generic_record_row",
    "_validate_generic_reply",
    "_validate_record_row_effect",
    "_validate_stands_on_patch",
    "run_stage2b",
]
