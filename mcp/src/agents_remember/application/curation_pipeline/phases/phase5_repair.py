"""Phase 5 MQC deterministic guards, card repair, lossless problem batching, and patch repair."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents_remember.memory_quality.knowledge_validator.rules_overviews import is_overview

from ..assembler import (
    PatchCall,
    apply_repair_patch_guarded,
    sync_attached_invariant_covers,
    sync_family_assigned_examined,
    sync_family_member_routes,
    write_strict_handoff,
)
from ..card_editor import (
    check_overview_citations_at_end,
    relocate_overview_r80_7_citations,
    requires_targeted_edits,
    resolve_confined_card_path,
)
from ..model_calls import ModelCallSpec
from ..phases.context import PhaseRun
from ..phases.phase1_cards import validate_card_decision
from ..phases.phase4_alignments import (
    align_kb_revision_kept_rows,
    align_unreanchored_moved_rows,
)
from ..phases.phase4_commit import run_fresh_rejudgments, select_affected_items
from ..prompt_requests import Phase1CardPromptRequest, RepairPromptRequest
from ..prompts import build_phase1_card_prompt, build_repair_prompt

_ADDED_ENTRY_RE = re.compile(r"\badded\s+((?:RLZ|PRF)-[A-Z0-9-]+)\b")
_INV_ID_RE = re.compile(r"\b(INV-[A-Z0-9]+)\b")
_MD_PATH_RE = re.compile(r"(?:onboarding/)?([A-Za-z0-9_./-]+\.md)")


@dataclass
class P5RepairFeedback:
    """Refusal feedback carried across Phase 5 MQC repair rounds."""

    schema_errors: list[str] = field(default_factory=list)
    blocked_flips: list[tuple[str, str, str]] = field(default_factory=list)
    writer_refusal: dict[str, Any] | None = None


def sanitize_mqc_value(value: Any) -> Any:
    """Strip non-deterministic temp paths, pair digests, and volatile row IDs before prompting."""

    text = json.dumps(value, ensure_ascii=False)
    text = re.sub(r"/tmp/[^\s\"'\\]+", "<temp-path>", text)
    text = re.sub(
        r"(Pair\s+digest\s*:\s*`?)[^\s\"',}`\\]+(`?)",
        r"\1<digest>\2",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\bROW-[A-Z0-9]+\b", "<row>", text)
    return json.loads(text)


def extract_mqc_problems(mqc: dict[str, Any]) -> list[Any]:
    """Return blocking findings from an MQC reply."""

    return list(mqc.get("blocking") or mqc.get("problems") or [])


def try_p5_r80_7_relocation(run: PhaseRun, mqc: dict[str, Any]) -> bool:
    """Deterministically relocate R80.7 citations on overview cards named in MQC blocking items."""

    cards = _r80_7_overview_cards(extract_mqc_problems(mqc))
    if not cards:
        return False
    originals: dict[str, str] = {}
    relocated: list[str] = []
    for card_rel in cards:
        moved_orig = _relocate_one_overview(run, card_rel)
        if moved_orig is not None:
            originals[card_rel] = moved_orig
            relocated.append(card_rel)
    if not relocated:
        return False
    reply = run.bridge.citation_fix(
        repo_id=run.cfg.ar.repo_id,
        contract_path=str(run.cfg.contract_path),
        documents=relocated,
        dry_run=False,
    )
    if not reply.get("ok"):
        for card_rel, orig in originals.items():
            resolve_confined_card_path(run.cfg.memory_root, card_rel).write_text(
                orig, encoding="utf-8"
            )
        return False
    return True


def _r80_7_overview_cards(problems: list[Any]) -> list[str]:
    cards: list[str] = []
    for problem in problems:
        text = json.dumps(problem, ensure_ascii=False)
        if "r80.7" not in text.lower() and "citations-at-end" not in text.lower():
            continue
        for match in _MD_PATH_RE.findall(text):
            cleaned = match.removeprefix("onboarding/")
            if is_overview(f"onboarding/{cleaned}") and cleaned not in cards:
                cards.append(cleaned)
    return sorted(cards)


def _relocate_one_overview(run: PhaseRun, card_rel: str) -> str | None:
    target = resolve_confined_card_path(run.cfg.memory_root, card_rel)
    if not target.is_file():
        return None
    original = target.read_text(encoding="utf-8")
    if not check_overview_citations_at_end(original):
        return None
    updated, moved = relocate_overview_r80_7_citations(original)
    if moved <= 0:
        return None
    target.write_text(updated, encoding="utf-8")
    run.provenance.deterministic_alignments.append(
        {"kind": "phase5_r80_7_citation_relocate", "card": card_rel, "relocated_lines": moved}
    )
    return original


def try_p5_added_covers_guard(run: PhaseRun, path: Path, mqc: dict[str, Any]) -> bool:
    """Fail-closed guard covering a single open invariant item whose missing IDs are verbatim ``added <ID>``."""

    problems = extract_mqc_problems(mqc)
    open_items = [p for p in problems if "knowledge-item-open" in json.dumps(p).lower()]
    if len(open_items) != 1:
        return False
    text = json.dumps(open_items[0], ensure_ascii=False)
    inv_matches = _INV_ID_RE.findall(text)
    added_ids = sorted(set(_ADDED_ENTRY_RE.findall(text)))
    if not inv_matches or not added_ids:
        return False
    subject = inv_matches[0]
    row = _find_invariant_history(run, subject)
    if row is None:
        return False
    covers = list(row.get("covers") or ()) if isinstance(row.get("covers"), list) else []
    existing_ids = {str(c.get("id") or "") for c in covers if isinstance(c, dict)}
    new_covers = [{"id": eid} for eid in added_ids if eid not in existing_ids]
    if not new_covers:
        return False
    row["covers"] = covers + new_covers
    run.provenance.deterministic_alignments.append(
        {"kind": "phase5_added_covers_guard", "subject": subject, "added_covers": added_ids}
    )
    write_strict_handoff(path, run.draft, run.provenance, {c.call_id for c in run.llm.calls})
    reply = run.bridge.knowledge_write(
        contract_path=str(run.cfg.contract_path),
        handoff_path=str(path),
        authorization_ref=run.cfg.authorization_ref,
        commit=True,
    )
    return bool(reply.get("ok"))


def _find_invariant_history(run: PhaseRun, subject: str) -> dict[str, Any] | None:
    for row in run.draft.history:
        if isinstance(row, dict) and str(row.get("subject") or "").strip() == subject:
            return row
    return None


def try_p5_non_r80_card_repair(run: PhaseRun, mqc: dict[str, Any], round_num: int) -> bool:
    """Repair non-R80.7 card findings when knowledge worklist openItemCount is zero."""

    gate = mqc.get("knowledgeGateSummary") or mqc.get("knowledgeGate") or {}
    if isinstance(gate, dict) and int(gate.get("openItemCount") or 0) > 0:
        return False
    problems = extract_mqc_problems(mqc)
    cards = _non_r80_card_targets(problems)
    if not cards:
        return False
    edited: list[str] = []
    originals: dict[str, str] = {}
    for card_rel in cards:
        orig = _repair_one_p5_card(run, card_rel, problems, round_num)
        if orig is not None:
            originals[card_rel] = orig
            edited.append(card_rel)
    if not edited:
        return False
    reply = run.bridge.citation_fix(
        repo_id=run.cfg.ar.repo_id,
        contract_path=str(run.cfg.contract_path),
        documents=edited,
        dry_run=False,
    )
    if not reply.get("ok"):
        for card_rel, orig in originals.items():
            resolve_confined_card_path(run.cfg.memory_root, card_rel).write_text(
                orig, encoding="utf-8"
            )
        return False
    return True


def _non_r80_card_targets(problems: list[Any]) -> list[str]:
    if not problems:
        return []
    cards: list[str] = []
    for problem in problems:
        text = json.dumps(problem, ensure_ascii=False)
        matches = _MD_PATH_RE.findall(text)
        if not matches:
            return []
        for match in matches:
            cleaned = match.removeprefix("onboarding/")
            if cleaned not in cards:
                cards.append(cleaned)
    return sorted(cards)


def _repair_one_p5_card(
    run: PhaseRun, card_rel: str, problems: list[Any], round_num: int
) -> str | None:
    target = resolve_confined_card_path(run.cfg.memory_root, card_rel)
    if not target.is_file():
        return None
    existing = target.read_text(encoding="utf-8")
    sanitized = sanitize_mqc_value(problems)
    prompt = build_phase1_card_prompt(
        Phase1CardPromptRequest(
            card_rel_path=card_rel,
            is_new_card=False,
            use_targeted_hunks=requires_targeted_edits(existing),
            existing_markdown=existing,
            retry_error=f"Phase 5 MQC card finding(s): {json.dumps(sanitized, ensure_ascii=False)[:1500]}",
            shared_diff_files=run.p0.leaf_shared_diff_files,
        )
    )
    call = run.llm.call_json(
        ModelCallSpec(
            phase="phase5_card_repair",
            slice_label=f"{card_rel}#r{round_num}",
            system_prompt=run.p0.static_system_prompt,
            user_prompt=prompt,
        )
    )
    ok, changed, updated, _err = validate_card_decision(
        run.cfg.memory_root, card_rel, existing, call.parsed_json
    )
    if not ok or not changed or updated is None:
        return None
    target.write_text(updated, encoding="utf-8")
    return existing


def partition_p5_problems(
    problems: list[Any],
    token_gate: Any,
    base_overhead: int,
    slice_label: str,
) -> list[list[Any]]:
    """Partition sanitized MQC problems into lossless prompt-fitting batches."""

    if not problems:
        return []
    try:
        return token_gate.partition_items(
            problems,
            render_item=lambda item: json.dumps(item, separators=(",", ":"), ensure_ascii=False),
            base_overhead_tokens=base_overhead,
            slice_label=slice_label,
        )
    except Exception:
        shrunk = [_shrink_single_problem(item) for item in problems]
        return [[item] for item in shrunk]


def _shrink_single_problem(item: Any) -> Any:
    if isinstance(item, str):
        return item[:2_000]
    if not isinstance(item, dict):
        return item
    slim: dict[str, Any] = {}
    for key, val in item.items():
        text = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
        slim[key] = text[:800] if len(text) > 800 else val
    return slim


def run_p5_mqc_repair_round(
    run: PhaseRun,
    path: Path,
    phase2: Any,
    mqc: dict[str, Any],
    round_state: tuple[int, P5RepairFeedback],
) -> None:
    """Execute one bounded Phase 5 MQC repair round, feeding refusals into the next round."""

    round_num, feedback = round_state
    sanitized_mqc = sanitize_mqc_value(mqc)
    sanitized_problems = sanitize_mqc_value(extract_mqc_problems(mqc))
    sys_tokens = run.llm.token_gate.count_text(run.p0.static_system_prompt).tokens
    batches = partition_p5_problems(
        sanitized_problems, run.llm.token_gate, sys_tokens + 4_000, f"phase5_mqc_r{round_num}"
    )
    mutated = False
    for b_idx, batch in enumerate(batches, start=1):
        mutated = (
            _apply_one_p5_batch(run, phase2, sanitized_mqc, (round_num, b_idx, batch), feedback)
            or mutated
        )
    if not mutated:
        return
    _run_p5_prewrite_syncs(run, phase2, sanitized_problems)
    write_strict_handoff(path, run.draft, run.provenance, {row.call_id for row in run.llm.calls})
    reply = run.bridge.knowledge_write(
        contract_path=str(run.cfg.contract_path),
        handoff_path=str(path),
        authorization_ref=run.cfg.authorization_ref,
        commit=True,
    )
    if reply.get("ok"):
        feedback.writer_refusal = None
        return
    feedback.writer_refusal = sanitize_mqc_value(reply)


def _apply_one_p5_batch(
    run: PhaseRun,
    phase2: Any,
    sanitized_mqc: dict[str, Any],
    batch_meta: tuple[int, int, list[Any]],
    feedback: P5RepairFeedback,
) -> bool:
    round_num, b_idx, batch = batch_meta
    items = select_affected_items(run.draft, batch)
    context: dict[str, Any] = {"quality": sanitized_mqc}
    if feedback.schema_errors:
        context["previous_repair_patch_schema_errors"] = list(feedback.schema_errors)
    if feedback.blocked_flips:
        context["blocked_unauthorized_flips"] = [
            {"subject": s, "before": old, "after": new} for s, old, new in feedback.blocked_flips
        ]
    if feedback.writer_refusal is not None:
        context["previous_writer_refusal"] = feedback.writer_refusal
    prompt = build_repair_prompt(
        RepairPromptRequest(
            phase_name="PHASE 5 — MEMORY-QUALITY REFUSAL REPAIR",
            round_num=round_num,
            problems=batch,
            affected_entries=items["entries"],
            affected_records=items["records"],
            affected_history=items["history"],
            context_snippets=context,
        )
    )
    call = run.llm.call_json(
        ModelCallSpec(
            phase="phase5_mqc_repair",
            slice_label=f"mqc_round{round_num}_b{b_idx}",
            system_prompt=run.p0.static_system_prompt,
            user_prompt=prompt,
        )
    )
    applied = apply_repair_patch_guarded(
        run.draft,
        call.parsed_json,
        run.provenance,
        PatchCall(
            call_id=call.call_id,
            phase="phase5_mqc_repair",
            prompt_sha256=call.prompt_sha256,
            reasoning=call.reasoning_text,
        ),
    )
    rejudged = run_fresh_rejudgments(run, phase2, applied.requested_rejudgments)
    if applied.applied or rejudged > 0:
        feedback.schema_errors = []
        feedback.blocked_flips = []
        return True
    feedback.schema_errors = list(applied.schema_errors)
    feedback.blocked_flips = list(applied.unauthorized_flips)
    return False


def _run_p5_prewrite_syncs(run: PhaseRun, phase2: Any, problems: list[Any]) -> None:
    sync_family_member_routes(
        run.draft,
        memory_root=run.cfg.memory_root,
        code_root=run.cfg.code_root,
        provenance=run.provenance,
    )
    sync_attached_invariant_covers(run.draft, run.provenance)
    sync_family_assigned_examined(run.draft, run.provenance)
    bases = getattr(phase2, "stored_base_by_id", None) or {}
    align_kb_revision_kept_rows(run.draft, problems, run.provenance, stored_base_by_id=bases)
    align_unreanchored_moved_rows(run.draft, problems, run.provenance)


__all__ = [
    "P5RepairFeedback",
    "extract_mqc_problems",
    "partition_p5_problems",
    "run_p5_mqc_repair_round",
    "sanitize_mqc_value",
    "try_p5_added_covers_guard",
    "try_p5_non_r80_card_repair",
    "try_p5_r80_7_relocation",
]
