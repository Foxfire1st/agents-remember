"""Target-confined scoped Reviewer MF-* finding repair engine inside the pipeline.

Verifies live code/memory trees against ``post_mqc_checkpoint.json`` and
``repair_verdict.json``, executes target-confined edits across cards, knowledge,
and route indexes, renews MQC/coherence/KIC, and promotes atomically.
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, get_args

from agents_remember.application.curation_pipeline.backends.factory import build_backend
from agents_remember.application.curation_pipeline.backends.protocol import CurationModelBackend
from agents_remember.kernel.agentic_settings import load_agentic_settings
from agents_remember.memory_quality.knowledge_validator.rules_overviews import is_overview
from agents_remember.models.knowledge.base import PROSE_MAX_LENGTH
from agents_remember.models.knowledge.graph import RealizationRole
from agents_remember.models.knowledge_files.documents import RECORD_DIRECTORIES

from .. import assembler as _asm
from .. import card_editor as _card_ed
from .. import post_mqc_checkpoint as _ckpt
from .. import prompts as _prompts
from ..ar_bridge import InProcessARBridge, extract_structured_mqc_findings
from ..assembler import HandoffDraft, ProvenanceLedger, write_strict_handoff
from ..batching import BatchModelClient
from ..config import MODEL_STOP_WORDS, HarnessAbort, PipelineConfig, StopReason, emit_pipeline_event
from ..lease import TerminationRequested
from ..orchestrator import CurationRunResult, OutputPaths, _finalize_repair_run, _FinalizeState
from ..post_mqc_checkpoint import PostMqcCheckpoint, write_post_mqc_checkpoint
from ..stage1 import card_repair as _card_rep
from ..worktree_tx import MemoryTransaction, PublicationResult, Publisher, enter_scratch_transaction
from . import mqc as _mqc
from . import repair_scope as _scope
from .coherence import _run_coherence
from .rejudge import Stage3Result, _execute_rejudgments, _refresh_route_index, _Stage3Context


@dataclass(frozen=True, slots=True)
class _RepairEnv:
    cfg: PipelineConfig
    verdict: _scope.RepairVerdictSpec
    checkpoint: PostMqcCheckpoint
    scope: _scope.RepairTargetScope
    ctx: _Stage3Context
    pre_kic_reports: Counter[tuple[str, str, str, str]]
    pre_memory_tree: str
    phases: dict[str, Any]
    result: CurationRunResult
    tx: MemoryTransaction | None = None


def _build_scoped_card_repair_prompt(env: _RepairEnv, *, prior_refusal: str | None = None) -> str:
    cards: list[dict[str, Any]] = []
    for card_rel in sorted(env.scope.allowed_cards):
        target = _card_ed.resolve_confined_card_path(env.cfg.memory_root, card_rel)
        existing = target.read_text(encoding="utf-8") if target.is_file() else None
        src_rel = card_rel.removeprefix("onboarding/").removesuffix(".md")
        cards.append(
            {
                "id": card_rel,
                "card_rel": card_rel,
                "must_use_targeted_hunks": _card_ed.requires_targeted_edits(existing),
                "existing_markdown": existing,
                "source_diff": env.ctx.stage0.file_diffs.get(src_rel, ""),
            }
        )
    payload = _prompts.sanitize_prompt_value(
        {
            "repair_round": env.verdict.repair_round,
            "sealed_findings": [
                {"findingId": f.finding_id, "description": f.description}
                for f in env.verdict.sealed_findings
            ],
            "verdict_excerpts": list(env.scope.verdict_excerpts),
            "allowed_cards": sorted(env.scope.allowed_cards),
            "cards": cards,
        },
        strip_roots=env.ctx.strip_roots,
    )
    refusal_line = (
        f"\nPREVIOUS CARD REPAIR REFUSED: {prior_refusal}\nFix and return valid JSON.\n"
        if prior_refusal
        else ""
    )
    return (
        f"=== STAGE 3 REVIEWER REPAIR: CARDS (ROUND {env.verdict.repair_round}) ===\n"
        "You may edit ONLY cards listed in `allowed_cards`. Off-target edits are refused.\n"
        'Return ONE JSON object: {"items": [{"id": "<card_rel>", "action": "keep"|"edit", '
        '"full_markdown": "<for <=40KB cards>", "targeted_hunks": [{"find": "...", "replace": "..."}], '
        '"withdrawn_refs": [], "reasoning": "..."}]}\n'
        f"{refusal_line}"
        f"--- INPUTS ---\n{_prompts.compact_json(payload)}\n"
    )


def _restore_card_pair(
    memory_root: Path, card_rel: str, saved: tuple[bytes | None, bytes | None]
) -> None:
    md_path = _card_ed.resolve_confined_card_path(memory_root, card_rel)
    for path, content in ((md_path, saved[0]), (md_path.with_suffix(".json"), saved[1])):
        if content is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(content)


def _apply_one_scoped_card_edit(env: _RepairEnv, decision: Mapping[str, Any]) -> str | None:
    card_rel = str(decision.get("id") or "").strip()
    if not card_rel:
        return None
    if card_rel not in env.scope.allowed_cards:
        raise HarnessAbort(
            StopReason.REPAIR_TARGET_VIOLATION,
            f"card repair targeted off-scope card {card_rel!r} "
            f"(allowed: {sorted(env.scope.allowed_cards)})",
        )
    target = _card_ed.resolve_confined_card_path(env.cfg.memory_root, card_rel)
    existing = target.read_text(encoding="utf-8") if target.is_file() else None
    outcome = _card_rep.validate_card_decision(existing, decision, code_root=env.cfg.code_root)
    if not outcome.ok:
        raise HarnessAbort(
            StopReason.REPAIR_EXHAUSTED,
            f"scoped card repair invalid for {card_rel}: {outcome.error}",
        )
    if not outcome.changed or outcome.updated_text is None:
        return None
    saved = _card_rep._read_card_pair_bytes(env.cfg.memory_root, card_rel)
    before_unresolved = _card_rep._sidecar_unresolved_targets(env.cfg.memory_root, card_rel)
    text = outcome.updated_text
    if is_overview(card_rel):
        text, _ = _card_ed.relocate_overview_r80_7_citations(text)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    doc_rel = card_rel.removeprefix("onboarding/")
    fix_reply = env.ctx.bridge.citation_fix(documents=[doc_rel], dry_run=False)
    after_unresolved = _card_rep._sidecar_unresolved_targets(env.cfg.memory_root, card_rel)
    new_unresolved = after_unresolved - before_unresolved
    if not _card_rep.citation_fix_clean(fix_reply) or new_unresolved:
        _restore_card_pair(env.cfg.memory_root, card_rel, saved)
        raise HarnessAbort(
            StopReason.REPAIR_EXHAUSTED,
            f"scoped card repair for {card_rel} failed citation_fix or increased unresolved "
            f"targets ({sorted(new_unresolved)})",
        )
    if card_rel not in env.ctx.stage1.edited_cards:
        env.ctx.stage1.edited_cards.append(card_rel)
    return card_rel


def _apply_scoped_card_items(env: _RepairEnv, items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    return [
        changed
        for decision in items
        if isinstance(decision, Mapping) and (changed := _apply_one_scoped_card_edit(env, decision))
    ]


def _run_scoped_card_repairs(env: _RepairEnv) -> list[str]:
    if not env.scope.needs_card_repair or not env.scope.allowed_cards:
        return []
    prompt = _build_scoped_card_repair_prompt(env)
    call = env.ctx.client.call_json(
        phase="stage3_review_repair_cards",
        slice_label=f"round_{env.verdict.repair_round}",
        user_prompt=prompt,
        use_shared_prefix=False,
    )
    try:
        return _apply_scoped_card_items(env, call.parsed_json.get("items"))
    except HarnessAbort as err:
        if err.stop_reason != StopReason.REPAIR_EXHAUSTED:
            raise
        env.ctx.client.telemetry.item_reasks += 1
        reask = env.ctx.client.call_json(
            phase="stage3_review_repair_cards_reask",
            slice_label=f"round_{env.verdict.repair_round}_reask",
            user_prompt=_build_scoped_card_repair_prompt(env, prior_refusal=err.detail),
            use_shared_prefix=False,
        )
        return _apply_scoped_card_items(env, reask.parsed_json.get("items"))


def _build_scoped_knowledge_repair_prompt(
    env: _RepairEnv,
    *,
    extra_problems: list[Any] | None = None,
    prior_refusal: str | None = None,
) -> str:
    target_blob = " ".join(sorted(env.scope.allowed_record_ids))
    affected_records = _mqc._load_committed_records(env.cfg.memory_root, target_blob)
    affected_history = [
        h
        for h in env.ctx.draft.history
        if str(h.get("subject") or "").strip() in env.scope.allowed_record_ids
    ]
    payload: dict[str, Any] = {
        "repair_round": env.verdict.repair_round,
        "sealed_findings": [
            {"findingId": f.finding_id, "description": f.description}
            for f in env.verdict.sealed_findings
        ],
        "verdict_excerpts": list(env.scope.verdict_excerpts),
        "allowed_record_ids": sorted(env.scope.allowed_record_ids),
        "allowed_rejudgment_subjects": dict(env.scope.allowed_rejudgment_subjects),
        "affected": {"records": affected_records, "history": affected_history},
        "context": {
            "leaf_id": env.ctx.stage0.leaf_id,
            "verified_tests": env.ctx.stage0.verified_test_nodeids,
        },
    }
    if extra_problems:
        payload["mqc_problems"] = extra_problems
    clean = _prompts.sanitize_prompt_value(payload, strip_roots=env.ctx.strip_roots)
    clean_refusal = (
        _prompts.sanitize_prompt_text(prior_refusal, strip_roots=env.ctx.strip_roots)
        if prior_refusal
        else ""
    )
    refusal_line = (
        f"\nPREVIOUS PATCH REFUSED: {clean_refusal}\nFix and return valid JSON.\n"
        if clean_refusal
        else ""
    )
    return (
        f"=== STAGE 3 REVIEWER REPAIR: KNOWLEDGE & HISTORY (ROUND {env.verdict.repair_round}) ===\n"
        "You may touch ONLY record IDs and subjects in `allowed_record_ids`.\n"
        "Only modify or rejudge a record if the Reviewer finding explicitly reports a defect in "
        "that knowledge record. If a record ID (e.g. INV-*) is only cited as cross-reference or "
        "comparison for an onboarding-card defect, return {} and leave knowledge untouched.\n"
        "Return ONE JSON repair patch object with optional list keys:\n"
        '{"upsert_entries": [...], "upsert_records": [...], "upsert_history": [...], '
        '"remove_entry_ids": [...], "remove_record_keys": [...], '
        '"remove_history_subjects": [...], '
        '"request_fresh_rejudgment_subjects": [{"subject": "INV-...", "trigger": "..."}]}\n'
        "For Reviewer-directed verdict changes on a named subject in `allowed_rejudgment_subjects`, "
        "request a fresh rejudgment under `request_fresh_rejudgment_subjects` (NEVER blindly flip "
        "a disposition and NEVER request rejudgment of an unnamed subject).\n"
        "For OM-6 DPD-* deferrals/confirmations, update the DPD-* record via `upsert_records` "
        "(when confirming) and/or emit its RecordRow via `upsert_history`.\n"
        "Never place 'onboarding:...' or history subjects in `upsert_records` (use "
        "`upsert_history` for history rows; onboarding cards are edited in card repair).\n"
        f"{refusal_line}"
        f"--- INPUTS ---\n{_prompts.compact_json(clean)}\n"
    )


def _tag_finding_rejudgments(
    requests: list[dict[str, str]], scope: _scope.RepairTargetScope
) -> list[dict[str, str]]:
    tagged: list[dict[str, str]] = []
    for req in requests:
        subj = str(req.get("subject") or "").strip()
        finding_id = scope.allowed_rejudgment_subjects.get(subj)
        if not finding_id:
            raise HarnessAbort(
                StopReason.REPAIR_TARGET_VIOLATION,
                f"rejudgment requested for unnamed subject {subj!r} "
                f"(allowed: {sorted(scope.allowed_rejudgment_subjects)})",
            )
        raw_trigger = str(req.get("trigger") or "reviewer_directed").strip()
        prefix = f"reviewer_finding:{finding_id}:"
        tagged_trigger = raw_trigger if raw_trigger.startswith(prefix) else f"{prefix}{raw_trigger}"
        tagged.append({"subject": subj, "trigger": tagged_trigger})
    return tagged


def _authorize_named_non_invariant_updates(
    patch: Mapping[str, Any],
    scope: _scope.RepairTargetScope,
    staged_prov: ProvenanceLedger,
    origin: _asm.CallOrigin,
) -> None:
    """Permit Reviewer-directed disposition transitions on explicitly named non-INV records."""
    for row in patch.get("upsert_history") or ():
        if not isinstance(row, Mapping):
            continue
        subj = str(row.get("subject") or "").strip()
        new_disp = str(row.get("disposition") or "").strip().lower()
        finding_id = scope.allowed_record_findings.get(subj) if not subj.startswith("INV-") else ""
        old_disp = staged_prov.baseline_dispositions.get(subj, "")
        if subj and new_disp and finding_id and old_disp and old_disp != new_disp:
            staged_prov.record_flip(
                _asm.DispositionFlipRecord(
                    "stage3_review_repair_knowledge",
                    subj,
                    old_disp,
                    new_disp,
                    f"reviewer_finding:{finding_id}:record_repair",
                    origin.call_id,
                    origin.prompt_sha256,
                )
            )


def _clone_staged_context(ctx: _Stage3Context) -> _Stage3Context:
    p = ctx.provenance
    staged_prov = ProvenanceLedger(
        list(p.items),
        list(p.disposition_flips),
        list(p.deterministic_alignments),
        dict(p.baseline_dispositions),
        p.started_at,
    )
    return replace(
        ctx,
        draft=copy.deepcopy(ctx.draft),
        provenance=staged_prov,
        stage2=replace(ctx.stage2, invariant_outcomes=copy.deepcopy(ctx.stage2.invariant_outcomes)),
    )


def _commit_staged_incremental(
    env: _RepairEnv,
    staged_ctx: _Stage3Context,
    inc: HandoffDraft,
    origin: _asm.CallOrigin,
    problems: list[Any],
) -> list[Any]:
    ctx = env.ctx
    orig_align_len = len(ctx.provenance.deterministic_alignments)
    post_flips = _mqc._run_prewrite_alignments(staged_ctx, inc, problems, enforce_flip_ban=True)
    if post_flips:
        raise HarnessAbort(
            StopReason.REPAIR_TARGET_VIOLATION,
            f"scoped repair post-alignment flips blocked: {post_flips}",
        )
    merged_violations = _scope.check_merged_work_confinement(
        inc.entries, inc.records, inc.history, env.scope
    )
    if merged_violations:
        raise HarnessAbort(
            StopReason.REPAIR_TARGET_VIOLATION,
            "scoped repair merged work violated target confinement before commit: "
            + "; ".join(merged_violations),
        )
    probs = _mqc._commit_mqc_incremental(
        staged_ctx, inc, env.verdict.repair_round, call_id=origin.call_id
    )
    ctx.provenance.deterministic_alignments.extend(
        staged_ctx.provenance.deterministic_alignments[orig_align_len:]
    )
    if probs:
        return probs
    _mqc._promote_staged_mqc_state(ctx, staged_ctx)
    return []


def _apply_and_commit_scoped_patch(
    env: _RepairEnv, patch: Mapping[str, Any], origin: _asm.CallOrigin, problems: list[Any]
) -> list[Any]:
    staged_ctx = _clone_staged_context(env.ctx)
    _authorize_named_non_invariant_updates(patch, env.scope, staged_ctx.provenance, origin)
    applied = _asm.apply_repair_patch_guarded(
        staged_ctx.draft, patch, staged_ctx.provenance, origin
    )
    unnamed = [
        x for x in applied.unauthorized_flips if x[0] not in env.scope.allowed_rejudgment_subjects
    ]
    if unnamed:
        raise HarnessAbort(
            StopReason.REPAIR_TARGET_VIOLATION,
            f"scoped repair attempted unauthorized disposition flip on unnamed subject(s): {unnamed}",
        )
    tagged = _tag_finding_rejudgments(applied.requested_rejudgments, env.scope)
    rows, recs, entries = _execute_rejudgments(staged_ctx, tagged, env.verdict.repair_round)
    inc = _mqc._incremental_draft(patch) if applied.applied else HandoffDraft()
    for entry in entries:
        inc.upsert_entry(entry)
    for row in rows:
        inc.upsert_history(row, allow_disposition_change=True)
    for rec in recs:
        inc.upsert_record(rec)
    if not (inc.entries or inc.records or inc.history):
        return [{"where": "patch", "message": e} for e in applied.schema_errors]
    return _commit_staged_incremental(env, staged_ctx, inc, origin, problems)


def _parse_indexed_where(raw_where: str) -> tuple[str, str, str] | None:
    trimmed = raw_where.removeprefix("upsert_")
    for section in ("entries", "records", "history"):
        prefix = f"{section}["
        if trimmed.startswith(prefix):
            close = trimmed.find("]", len(prefix))
            index_text = trimmed[len(prefix) : close] if close != -1 else ""
            return (section, index_text, trimmed[close + 1 :]) if index_text.isdigit() else None
    return None


def _strip_got_suffix(message: str) -> str:
    pos = message.rfind("(got ") if message.endswith(")") else -1
    if pos == -1:
        return message
    field, sep, _value = message[pos + 5 : -1].partition("=")
    if sep and field and all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in field):
        return message[:pos].rstrip()
    return message


def _format_where_from_problem(error: Mapping[str, Any]) -> str:
    if raw := str(error.get("where") or "").strip():
        return raw
    sec, idx, field = (
        str(error.get("where_section") or "").strip(),
        error.get("where_index"),
        str(error.get("where_field") or "").strip(),
    )
    if sec in {"entries", "records", "history"} and isinstance(idx, int):
        suffix = f".{field}" if field else ""
        return f"upsert_{sec}[{idx if idx >= 1 else idx + 1}]{suffix}"
    return field or sec


_SHAPE_PROBLEM_CODES: frozenset[str] = frozenset({"", "handoff-validation-problem"})
_REALIZATION_ROLES_CSV = ", ".join(get_args(RealizationRole))

_SEMANTIC_PROBLEM_GUIDANCE: Mapping[str, str] = {
    "realization_role_unknown": (
        "[realization_role_unknown] Target or entry realization role is outside the allowed "
        f"vocabulary. Use one of {_REALIZATION_ROLES_CSV}, or omit 'role' to inherit the "
        "entry's 'realization_role'."
    ),
    "realization_rationale_absent": (
        "[realization_rationale_absent] Target has no authored rationale. Author why each "
        "place carries the obligation as the target's 'rationale', or state the entry's "
        "'realization_rationale' as the explicit default for every target without one; "
        "the writer does not generate rationale text."
    ),
    "realization_value_not_text": (
        "[realization_value_not_text] Realization value must be a JSON string. Write each "
        "'rationale', 'role', 'governing_route', 'realization_rationale', 'realization_role', "
        "and 'authority.governing_route' as one JSON string, or omit optional fields."
    ),
    "realization_governing_route_absent_literal": (
        "[realization_governing_route_absent_literal] Do not write the literal word 'absent' "
        "for 'governing_route' or 'authority.governing_route'; omit the field when no route "
        "governs the target or entry."
    ),
    "realization_rationale_too_long": (
        f"[realization_rationale_too_long] Realization 'rationale' exceeds the "
        f"{PROSE_MAX_LENGTH}-character limit. Shorten each rationale to fit within "
        f"{PROSE_MAX_LENGTH} characters."
    ),
    "developer_raise_forbidden": (
        "[developer_raise_forbidden] Disposition 'raise' is forbidden when "
        "allow_developer_raise is false; use an allowed non-raise disposition."
    ),
}

_NON_REDACT_KEYS = frozenset(
    {"id", "subject", "key", "invariant_id", "path", "code", "rule", "where", "entry"}
)
_SAFE_VOCAB_WORDS = (
    "file symbol line_range clause constraint satisfied violated moved kept changed extended "
    "retired deferred no_impact clarify strengthen weaken restructure active "
    "under_reconsideration absent target role rationale evidence because ref considered proofs "
    "repoint deferralIds replace_evidence governing_route realization_role realization_rationale "
    "fields status title scope admission reason disposition statement locator kind entries "
    "records history"
)
_SAFE_VOCAB = (
    frozenset(_SAFE_VOCAB_WORDS.split())
    | frozenset(get_args(RealizationRole))
    | frozenset(RECORD_DIRECTORIES)
)

_FIELD_SHAPE_GUIDANCE: Mapping[str, tuple[str, str]] = {
    "target": (
        "'target' is a list",
        "'target' must be a JSON array, even for a single target. "
        'Example: "target": [{"path": "relative/file.py", "locator": {"kind": "file"}, '
        '"rationale": "<why this place carries the obligation>"}]. '
        "Preserve the authorized path and locator.",
    ),
    "evidence": (
        "'evidence' is text or a list of text",
        "'evidence' must be a JSON string or a JSON array of strings.",
    ),
    "ref": (
        "'ref' is an object",
        "'ref' must be a JSON object naming one row, invariant, or record reference.",
    ),
    "because": (
        "'because' is a list",
        "'because' must be a JSON array of decision IDs or requirement objects "
        '(for example ["DEC-..."]), never a bare string.',
    ),
    "considered": (
        "'considered' is a list",
        "'considered' must be a JSON array of non-blank family ID strings.",
    ),
    "proofs": (
        "'proofs' is a list",
        '\'proofs\' must be a JSON array of proof objects ({"test": ..., "facet": ...}).',
    ),
    "repoint": (
        "'repoint' is a list",
        '\'repoint\' must be a JSON array of repoint objects ({"link": ..., "path": ..., "locator": ...}).',
    ),
    "deferralIds": (
        "'deferralIds' is a non-empty list",
        "'deferralIds' must be a non-empty JSON array of deferral ID strings (\"DFR-...\").",
    ),
    "replace_evidence": (
        "replace_evidence is a boolean",
        "'replace_evidence' must be a JSON boolean (true or false).",
    ),
}

_PY_TO_JSON_KIND: Mapping[str, str] = dict(
    dict="object",
    list="array",
    str="string",
    int="number",
    float="number",
    bool="boolean",
    NoneType="null",
)


def _json_value_kind(value: Any) -> str | None:
    if isinstance(value, Mapping):
        return "object"
    return _PY_TO_JSON_KIND.get(type(value).__name__)


def _lookup_submitted_item(
    patch: Mapping[str, Any] | None,
    raw_where: str,
) -> tuple[str, Mapping[str, Any] | None]:
    parsed = _parse_indexed_where(raw_where)
    if parsed is None:
        return raw_where, None
    section, index_text, suffix = parsed
    display_where = f"upsert_{section}[{index_text}]{suffix}"
    if not isinstance(patch, Mapping):
        return display_where, None
    items = [item for item in (patch.get(f"upsert_{section}") or ()) if isinstance(item, Mapping)]
    idx = int(index_text) - 1
    item = items[idx] if 0 <= idx < len(items) else None
    if item is not None and "(" not in display_where:
        ident = str(item.get("id") or item.get("subject") or item.get("key") or "").strip()
        if ident:
            display_where = f"upsert_{section}[{index_text}] ({ident}){suffix}"
    return display_where, item


def _is_field_shape_mismatch(
    error: Mapping[str, Any], message: str, prefix: str, field: str
) -> bool:
    code = str(error.get("code") or "").strip()
    if code not in _SHAPE_PROBLEM_CODES:
        return False
    return message.startswith(prefix) or (
        str(error.get("where_field") or "") == field and bool(error.get("expected_kind"))
    )


def _observed_clause(observed: str | None) -> str:
    if not observed:
        return ""
    return (
        " Received null."
        if observed == "null"
        else f" Received {'an' if observed in {'object', 'array'} else 'a'} {observed}."
    )


def _extract_problem_code(error: Mapping[str, Any], message: str) -> str:
    if code := str(error.get("code") or "").strip():
        return code
    if message.startswith("[") and (end := message.find("]")) > 1:
        return message[1:end].strip()
    return ""


def _scrub_quoted_after(text: str) -> str:
    for marker in (" is '", ' is "', " got '", ' got "'):
        quote, prefix, out, pos = marker[-1], marker[:-1], [], 0
        while (hit := text.find(marker, pos)) != -1:
            out.extend((text[pos:hit], prefix, "<redacted>"))
            idx = hit + len(marker)
            while idx < len(text) and text[idx] != quote:
                idx += 2 if text[idx] == "\\" and idx + 1 < len(text) else 1
            pos = idx + 1 if idx < len(text) else idx
        text = "".join((*out, text[pos:]))
    return text


def _collect_submitted_strings(
    obj: Any, out: set[str], key: str = "", *, in_proofs: bool = False
) -> None:
    if isinstance(obj, str):
        val = obj.strip()
        if val and (in_proofs or key not in _NON_REDACT_KEYS) and val not in _SAFE_VOCAB:
            out.add(val)
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            ks = str(k)
            if (in_p := in_proofs or ks == "proofs") or ks not in _NON_REDACT_KEYS:
                _collect_submitted_strings(v, out, ks, in_proofs=in_p)
    elif isinstance(obj, (list, tuple)):
        for elem in obj:
            _collect_submitted_strings(elem, out, key, in_proofs=in_proofs)


def _sanitize_fallback_error_message(message: str, source: Mapping[str, Any] | None) -> str:
    if message.startswith("not a test reference:"):
        tail = message[idx + 2 :] if (idx := message.rfind("; write ")) != -1 else ""
        return f"Invalid test reference; {tail}" if tail else "Invalid test reference"
    cleaned = _strip_got_suffix(message)
    if (semi := cleaned.rfind("; got ")) != -1:
        cleaned = cleaned[:semi].rstrip()
    cleaned = _scrub_quoted_after(cleaned)
    if source is not None:
        values: set[str] = set()
        _collect_submitted_strings(source, values)
        for val in sorted(values, key=len, reverse=True):
            for quoted in (repr(val), json.dumps(val)):
                cleaned = cleaned.replace(quoted, "<redacted>")
            if len(val) >= 4 and (len(val) >= 8 or any(not ch.islower() for ch in val)):
                cleaned = cleaned.replace(val, "<redacted>")
    return cleaned.replace(" | ", " or ").strip()


def _format_one_scoped_record_error(
    error: Mapping[str, Any],
    patch: Mapping[str, Any] | None,
) -> str:
    raw_where, message = _format_where_from_problem(error), str(error.get("message") or "").strip()
    display_where, item = _lookup_submitted_item(patch, raw_where)
    subject = str(error.get("subject") or error.get("target_id") or "").strip()
    if display_where and subject and "(" not in display_where:
        display_where = f"{display_where} ({subject})"
    if guidance := _SEMANTIC_PROBLEM_GUIDANCE.get(_extract_problem_code(error, message)):
        return f"{display_where}: {guidance}" if display_where else guidance
    for field, (prefix, guidance) in _FIELD_SHAPE_GUIDANCE.items():
        if _is_field_shape_mismatch(error, message, prefix, field):
            raw_obs = str(error.get("observed_kind") or "")
            observed = _PY_TO_JSON_KIND.get(raw_obs, raw_obs) or (
                _json_value_kind(item[field]) if item is not None and field in item else None
            )
            body = f"{guidance}{_observed_clause(observed)}"
            return f"{display_where}: {body}" if display_where else body
    cleaned = _sanitize_fallback_error_message(message, item if item is not None else patch)
    if display_where and not cleaned.startswith(display_where):
        return f"{display_where}: {cleaned}" if cleaned else display_where
    return cleaned


def _format_scoped_record_errors(
    errors: Sequence[Any], patch: Mapping[str, Any] | None, *, strip_roots: Sequence[str] = ()
) -> str:
    rows = [e if isinstance(e, Mapping) else {"message": str(e)} for e in errors]
    parts = [r for row in rows if (r := _format_one_scoped_record_error(row, patch))]
    return _prompts.sanitize_prompt_text("; ".join(parts), strip_roots=strip_roots)


def _check_scoped_record_errors(patch: Mapping[str, Any]) -> list[dict[str, Any]]:
    errors = _mqc._check_patch_record_keys(patch)
    msg = f"invalid record kind; allowed kinds are {sorted(RECORD_DIRECTORIES)}"
    for idx, rec in enumerate(patch.get("upsert_records") or (), start=1):
        if (
            isinstance(rec, Mapping)
            and (k := str(rec.get("kind") or "").strip())
            and k not in RECORD_DIRECTORIES
        ):
            errors.append({"where": f"upsert_records[{idx}]", "message": msg})
    return errors


def _call_confined_scoped_patch(
    env: _RepairEnv,
    *,
    phase: str,
    slice_label: str,
    extra_problems: list[Any] | None = None,
    prior_refusal: str | None = None,
) -> Any:
    call = env.ctx.client.call_json(
        phase=phase,
        slice_label=slice_label,
        user_prompt=_build_scoped_knowledge_repair_prompt(
            env, extra_problems=extra_problems, prior_refusal=prior_refusal
        ),
        use_shared_prefix=False,
    )
    confinement_errs = _scope.check_patch_target_confinement(
        call.parsed_json, env.scope, draft_entries=env.ctx.draft.entries
    )
    if confinement_errs:
        raise HarnessAbort(
            StopReason.REPAIR_TARGET_VIOLATION,
            "scoped repair patch violated target confinement: " + "; ".join(confinement_errs),
        )
    return call


def _run_scoped_knowledge_patch(
    env: _RepairEnv, *, slice_label: str, extra_problems: list[Any] | None = None
) -> tuple[list[Any], Mapping[str, Any]]:
    call = _call_confined_scoped_patch(
        env,
        phase="stage3_review_repair_knowledge",
        slice_label=slice_label,
        extra_problems=extra_problems,
    )
    if key_errors := _check_scoped_record_errors(call.parsed_json):
        env.ctx.client.telemetry.item_reasks += 1
        err_msg = _format_scoped_record_errors(
            key_errors, call.parsed_json, strip_roots=env.ctx.strip_roots
        )
        call = _call_confined_scoped_patch(
            env,
            phase="stage3_review_repair_knowledge_reask",
            slice_label=f"{slice_label}_reask",
            extra_problems=extra_problems,
            prior_refusal=err_msg,
        )
        if key_errors := _check_scoped_record_errors(call.parsed_json):
            final_err = _format_scoped_record_errors(
                key_errors, call.parsed_json, strip_roots=env.ctx.strip_roots
            )
            raise HarnessAbort(
                StopReason.REPAIR_EXHAUSTED,
                f"scoped repair patch schema invalid after reask: {final_err}",
            )
    origin = _asm.CallOrigin(
        call.call_id, "stage3_review_repair_knowledge", call.prompt_sha256, call.reasoning_text
    )
    probs = _apply_and_commit_scoped_patch(env, call.parsed_json, origin, extra_problems or [])
    return probs, call.parsed_json


def _ensure_post_repair_mqc(env: _RepairEnv) -> None:
    ctx, mqc = env.ctx, _mqc._check_mqc(env.ctx)
    for mqc_round in range(1, max(1, ctx.cfg.max_repair_rounds) + 1):
        if _mqc._quality_eligible(mqc):
            return
        if not (findings := extract_structured_mqc_findings(mqc)):
            break
        _run_scoped_knowledge_patch(
            env, slice_label=f"r{env.verdict.repair_round}_mqc_{mqc_round}", extra_problems=findings
        )
        mqc = _mqc._check_mqc(ctx)
    if not _mqc._quality_eligible(mqc):
        raise HarnessAbort(
            StopReason.MQC_REPAIR_EXHAUSTED,
            f"post-repair memory_quality_check not ready-for-closeout: "
            f"blocking={mqc.get('blockingCount')}, status={mqc.get('qualityChecklistStatus')}",
        )


def _kic_report_identities(integrity: Mapping[str, Any]) -> Counter[tuple[str, str, str, str]]:
    return Counter(
        (
            str(it.get("rule") or it.get("code") or ""),
            str(it.get("path") or it.get("where") or ""),
            str(it.get("field") or ""),
            str(it.get("message") or ""),
        )
        for it in (integrity.get("violations") or ())
        if isinstance(it, Mapping)
    )


def _assert_post_repair_integrity(env: _RepairEnv) -> None:
    integrity = env.ctx.bridge.knowledge_integrity_check()
    refusals, reports = (
        int(integrity.get("refusalCount") or 0),
        int(integrity.get("reportCount") or 0),
    )
    new_reports = sum((_kic_report_identities(integrity) - env.pre_kic_reports).values())
    counts = {"refusalCount": refusals, "reportCount": reports, "newReportCount": new_reports}
    env.phases["knowledge_integrity_check"] = {"ok": integrity.get("ok"), **counts}
    passed = bool(integrity.get("ok") and refusals == 0 and new_reports == 0)
    emit_pipeline_event(
        getattr(env.cfg, "event_sink", None),
        "gate_checked",
        gate="knowledge_integrity_check",
        ok=passed,
        **counts,
    )
    if not passed:
        raise HarnessAbort(
            StopReason.MQC_REPAIR_EXHAUSTED,
            f"post-repair knowledge_integrity_check failed "
            f"(refusals={refusals}, reports={reports}, new_reports={new_reports})",
        )


def _renew_mqc_coherence_and_integrity(env: _RepairEnv) -> None:
    _emit_repair(env, "stage_started", stage="repair_renewal")
    _ensure_post_repair_mqc(env)
    _run_coherence(env.ctx, attempt_round=env.verdict.repair_round)
    _assert_post_repair_integrity(env)
    _emit_repair(env, "stage_completed", stage="repair_renewal", ok=True)


def _emit_repair(env: _RepairEnv, kind: str, **fields: Any) -> None:
    emit_pipeline_event(
        getattr(env.cfg, "event_sink", None), kind, runId=env.result.run_id, **fields
    )


def _assert_repair_delta_confined_and_nonempty(
    env: _RepairEnv, tx: MemoryTransaction, *, phase_label: str
) -> None:
    off_target = tx.validate_confinement(env.scope, leaf_id=env.checkpoint.leaf_id)
    if off_target:
        raise HarnessAbort(
            StopReason.REPAIR_TARGET_VIOLATION,
            f"{phase_label} modified off-target memory files: {off_target}",
        )
    if tx.candidate_delta().is_empty:
        raise HarnessAbort(
            StopReason.REPAIR_NO_PROGRESS,
            f"{phase_label} produced zero net change on the memory tree; "
            "refusing to re-submit an unchanged candidate",
        )


def _snapshot_repair_artifacts(handoff: Path, out: Path) -> list[tuple[Path, bytes | None]]:
    paths = (handoff, out / _ckpt.CHECKPOINT_FILENAME, out / _ckpt.CHECKPOINT_REFS_FILENAME)
    return [(p, p.read_bytes() if p.is_file() else None) for p in paths]


def _restore_artifact_snapshots(snapshots: Sequence[tuple[Path, bytes | None]]) -> None:
    for path, prior in snapshots:
        if prior is None:
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(prior)


def _write_repair_artifacts_atomic(
    env: _RepairEnv, live_cfg: PipelineConfig, pub: PublicationResult, edited_cards: list[str]
) -> None:
    ctx, out_dir = env.ctx, live_cfg.out_dir
    final_code_tree = _ckpt.capture_live_tree(live_cfg.code_root)
    write_strict_handoff(ctx.result.handoff_path, ctx.draft, ctx.provenance, ctx.logged_ids)
    summaries = {
        "repairRound": env.verdict.repair_round,
        "findingsAddressed": list(env.verdict.remaining_finding_ids),
        "editedCards": edited_cards,
    }
    inputs = _ckpt.CheckpointBuildInputs(
        env.verdict.repair_round,
        env.result.run_id,
        live_cfg.contract_path,
        live_cfg.code_root,
        live_cfg.memory_root,
        ctx.stage0,
        ctx.stage1,
        ctx.stage2,
        ctx.draft,
        ctx.provenance,
        sorted(ctx.logged_ids),
        summaries,
        final_code_tree,
        pub.live_memory_tree,
    )
    env.result.checkpoint_path = write_post_mqc_checkpoint(
        out_dir, _ckpt.build_post_mqc_checkpoint(inputs)
    ).as_posix()


def _apply_repair_publication_summary(env: _RepairEnv, pub: PublicationResult | None) -> None:
    if pub is None:
        return
    env.result.briefs_manifest = (
        dict(pub.briefs_manifest)
        if isinstance(pub.briefs_manifest, Mapping)
        else pub.briefs_manifest.to_dict()
    )
    env.result.briefs_problem = pub.briefs_problem
    env.phases["publication"] = pub.to_summary()


def _record_repair_completion(
    env: _RepairEnv, pub: PublicationResult, edited_cards: list[str]
) -> None:
    _apply_repair_publication_summary(env, pub)
    env.result.ok, env.result.state = True, "completed"
    env.result.stop_reason = MODEL_STOP_WORDS[StopReason.CLOSED]
    env.result.detail = (
        f"Scoped Reviewer repair round {env.verdict.repair_round} closed for "
        f"{', '.join(env.verdict.remaining_finding_ids)}."
    )
    env.result.counts = {
        "repairRound": env.verdict.repair_round,
        "findingsAddressed": len(env.verdict.remaining_finding_ids),
        "editedCards": len(edited_cards),
        "coherenceJudgments": env.ctx.result.coherence_judgments,
        "llmCalls": len(env.ctx.client.calls),
        "itemReasks": env.ctx.client.telemetry.item_reasks,
    }


def _execute_scoped_repair(
    env: _RepairEnv, live_cfg: PipelineConfig, live_bridge: InProcessARBridge
) -> None:
    assert env.tx is not None
    tx, r_num = env.tx, env.verdict.repair_round
    findings = list(env.verdict.remaining_finding_ids)
    _emit_repair(env, "round_started", round=r_num, findings=findings)
    _emit_repair(env, "stage_started", stage="repair_edits")
    edited_cards = _run_scoped_card_repairs(env)
    if env.scope.needs_knowledge_repair and env.scope.allowed_record_ids:
        probs, last_patch = _run_scoped_knowledge_patch(env, slice_label=f"round_{r_num}")
        if probs:
            fmt = _format_scoped_record_errors(
                probs[:3], last_patch, strip_roots=env.ctx.strip_roots
            )
            raise HarnessAbort(
                StopReason.REPAIR_EXHAUSTED, f"scoped knowledge repair commit refused: {fmt}"
            )
    if env.scope.needs_route_index or edited_cards:
        _refresh_route_index(env.ctx)
    _assert_repair_delta_confined_and_nonempty(env, tx, phase_label="scoped repair")
    _emit_repair(env, "stage_completed", stage="repair_edits", ok=True)
    _renew_mqc_coherence_and_integrity(env)
    _assert_repair_delta_confined_and_nonempty(env, tx, phase_label="post-repair renewal")
    artifacts = _snapshot_repair_artifacts(env.ctx.result.handoff_path, live_cfg.out_dir)
    try:
        pub = Publisher().promote_and_finalize(
            tx,
            run_live_mqc=live_bridge.memory_quality_check,
            publish_live_coherence=live_bridge.publish_coherence_live,
            after_finalize=lambda p: _write_repair_artifacts_atomic(env, live_cfg, p, edited_cards),
        )
    except BaseException as exc:
        if isinstance(exc, TerminationRequested) and tx.last_publication is not None:
            _apply_repair_publication_summary(env, tx.last_publication)
        else:
            _restore_artifact_snapshots(artifacts)
            env.result.checkpoint_path = ""
        raise
    _record_repair_completion(env, pub, edited_cards)


@dataclass(slots=True)
class _RepairRunInit:
    cfg: PipelineConfig
    repair_verdict_path: Path
    bridge: InProcessARBridge
    client: BatchModelClient
    out: OutputPaths
    phases: dict[str, Any]
    result: CurationRunResult
    expected_verdict_sha256: str = ""


def _verify_verdict_digest(path: Path, expected_sha256: str) -> None:
    if not expected_sha256:
        return
    try:
        actual = hashlib.sha256(path.resolve().read_bytes()).hexdigest()
    except OSError as error:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT, f"unreadable immutable repair verdict {path}: {error}"
        ) from error
    if actual != expected_sha256:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            f"repair verdict digest mismatch (expected={expected_sha256}, actual={actual})",
        )


def _load_canonical_mem_review_state(
    cfg: PipelineConfig, checkpoint: PostMqcCheckpoint
) -> Mapping[str, Any]:
    coord = cfg.ar.coordination_root
    if coord is None or not checkpoint.task_doc_rel:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            "cannot verify canonical memoryReviewState: missing coordination root or task_doc_rel",
        )
    task_json = coord / "tasks" / cfg.ar.repo_id / checkpoint.task_doc_rel
    try:
        doc = json.loads(task_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT, f"cannot read canonical task document {task_json}: {error}"
        ) from error
    mem_state = doc.get("memoryReviewState") if isinstance(doc, Mapping) else None
    if not isinstance(mem_state, Mapping):
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT, "canonical memoryReviewState is missing from task document"
        )
    return mem_state


def _verify_canonical_review_alignment(
    cfg: PipelineConfig, checkpoint: PostMqcCheckpoint, verdict: _scope.RepairVerdictSpec
) -> None:
    mem_state = _load_canonical_mem_review_state(cfg, checkpoint)
    rounds = mem_state.get("recordedRounds") or []
    latest = rounds[-1] if rounds and isinstance(rounds[-1], Mapping) else None
    if latest is None:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            "canonical memoryReviewState lacks a recorded round for repair",
        )
    actual = (
        str(latest.get("verdict") or "").strip().lower(),
        int(latest.get("round") or 0),
        str(latest.get("memoryTree") or ""),
        str(latest.get("verdictRef") or "").strip(),
        sorted(str(fid).strip() for fid in (mem_state.get("remainingFindingIds") or ())),
    )
    expected = (
        "block",
        verdict.review_round,
        verdict.expected_memory_tree,
        verdict.verdict_ref.strip(),
        sorted(verdict.remaining_finding_ids),
    )
    if actual != expected:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            f"repair verdict drifted from canonical memoryReviewState (actual={actual}, expected={expected})",
        )


def _prepare_repair_env(
    init: _RepairRunInit,
) -> tuple[_RepairEnv, HandoffDraft, ProvenanceLedger, set[str]]:
    cfg = init.cfg
    _verify_verdict_digest(init.repair_verdict_path, init.expected_verdict_sha256)
    verdict = _scope.load_repair_verdict_spec(init.repair_verdict_path)
    init.client.call_id_prefix = f"r{verdict.repair_round}-"
    checkpoint = _ckpt.load_post_mqc_checkpoint(verdict.checkpoint_path)
    init.result.leaf_id = checkpoint.leaf_id
    _live_code, live_mem = _ckpt.verify_checkpoint_live_trees(
        checkpoint,
        code_root=cfg.code_root,
        memory_root=cfg.memory_root,
        expected_memory_tree=verdict.expected_memory_tree,
        expected_code_tree=verdict.expected_code_tree,
    )
    _verify_canonical_review_alignment(cfg, checkpoint, verdict)
    stage0, stage1, stage2, draft, provenance, prior_call_ids = _ckpt.restore_stage_objects(
        checkpoint
    )
    scope = _scope.derive_repair_target_scope(cfg.memory_root, verdict)
    pre_kic = _kic_report_identities(init.bridge.knowledge_integrity_check())
    ctx = _Stage3Context(
        cfg,
        stage0,
        stage1,
        stage2,
        init.bridge,
        init.client,
        draft,
        provenance,
        Stage3Result(handoff_path=init.out.handoff),
        frozenset(prior_call_ids),
    )
    env = _RepairEnv(
        cfg, verdict, checkpoint, scope, ctx, pre_kic, live_mem, init.phases, init.result
    )
    return env, draft, provenance, prior_call_ids


def _run_repair_in_transaction(
    cfg: PipelineConfig, bridge: InProcessARBridge, client: BatchModelClient, env: _RepairEnv
) -> None:
    with enter_scratch_transaction(cfg, bridge, client, expected_pre_tree=env.pre_memory_tree) as (
        tx,
        scratch_cfg,
        scratch_bridge,
    ):
        scratch_ctx = replace(env.ctx, cfg=scratch_cfg, bridge=scratch_bridge)
        _execute_scoped_repair(replace(env, cfg=scratch_cfg, ctx=scratch_ctx, tx=tx), cfg, bridge)


def _init_repair_runtime(
    cfg: PipelineConfig, out: OutputPaths, backend: CurationModelBackend | None
) -> tuple[InProcessARBridge, CurationModelBackend, BatchModelClient, CurationRunResult]:
    run_id = (
        f"curate-repair-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:8]}"
    )
    bridge = InProcessARBridge(cfg)
    model_backend = backend or build_backend(
        load_agentic_settings(bridge.runtime.coordination_root, bridge.runtime.workspace_root),
        bridge.runtime,
    )
    client = BatchModelClient(
        backend=model_backend,
        system_prompt=_prompts.build_system_contract(),
        strip_roots=(str(cfg.code_root), str(cfg.memory_root), str(cfg.out_dir)),
        event_sink=getattr(cfg, "event_sink", None),
    )
    result = CurationRunResult(
        False,
        "running",
        "",
        run_id,
        out_dir=cfg.out_dir.as_posix(),
        llm_calls_path=out.llm_calls.as_posix(),
        provenance_path=out.provenance.as_posix(),
        handoff_path=out.handoff.as_posix(),
    )
    return bridge, model_backend, client, result


def _record_repair_stop(
    result: CurationRunResult,
    phases: dict[str, Any],
    stop_spec: tuple[str, str, str],
    detail: str,
) -> None:
    state, stop_reason, phase_reason = stop_spec
    result.ok, result.state, result.stop_reason, result.detail = False, state, stop_reason, detail
    phases["stop"] = {"reason": phase_reason, "detail": detail}


def run_scoped_review_repair(
    cfg: PipelineConfig,
    *,
    repair_verdict_path: Path,
    expected_verdict_sha256: str = "",
    backend: CurationModelBackend | None = None,
    fail_fast: bool = False,
) -> CurationRunResult:
    """Execute one target-confined scoped Reviewer MF-* repair round in an isolated transaction."""
    out = OutputPaths(cfg.out_dir)
    out.ensure()
    bridge, model_backend, client, result = _init_repair_runtime(cfg, out, backend)
    phases: dict[str, Any] = {}
    draft, provenance, prior_call_ids = HandoffDraft(), ProvenanceLedger(), set[str]()
    try:
        init = _RepairRunInit(
            cfg, repair_verdict_path, bridge, client, out, phases, result, expected_verdict_sha256
        )
        env, draft, provenance, prior_call_ids = _prepare_repair_env(init)
        _run_repair_in_transaction(cfg, bridge, client, env)
    except HarnessAbort as abort:
        word = MODEL_STOP_WORDS.get(abort.stop_reason, abort.stop_reason.value)
        _record_repair_stop(
            result, phases, ("stopped", word, abort.stop_reason.value), abort.detail
        )
        if fail_fast:
            raise
    except TerminationRequested as exc:
        _record_repair_stop(
            result, phases, ("stopped", "terminated", "TerminationRequested"), str(exc)
        )
        exc.run_result = result
        raise
    except Exception as exc:
        word = MODEL_STOP_WORDS[StopReason.BACKEND_ERROR]
        _record_repair_stop(
            result, phases, ("error", word, type(exc).__name__), f"{type(exc).__name__}: {exc}"
        )
        raise
    finally:
        result.phases = phases
        flush_draft = draft if result.checkpoint_path else HandoffDraft()
        state = _FinalizeState(
            cfg,
            bridge,
            model_backend,
            client,
            flush_draft,
            provenance,
            result,
            frozenset(prior_call_ids),
        )
        _finalize_repair_run(state, out)
    return result


__all__ = ["run_scoped_review_repair"]
