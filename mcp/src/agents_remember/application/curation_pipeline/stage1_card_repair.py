"""Stage 1 card edit validation, Pass-2 citation_fix repair, and onboarding trace emission."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents_remember.application.knowledge_worklist.unexplained import answering_trace_subjects
from agents_remember.memory_quality.knowledge_validator.rules_overviews import is_overview
from agents_remember.worktrees.modules.onboarding_trace import counted_change

from .ar_bridge import InProcessARBridge
from .assembler import CallOrigin, EmittedBatch, HandoffDraft, ProvenanceLedger, register_emitted
from .batching import (
    BatchModelClient,
    CallRecord,
    chunk_stale_refs,
    max_stale_refs_per_chunk,
)
from .card_editor import (
    CardEditOutcome,
    TargetedEditHunk,
    apply_full_card_write,
    apply_targeted_hunks,
    normalize_withdrawn_refs,
    relocate_overview_r80_7_citations,
    requires_targeted_edits,
    resolve_confined_card_path,
    verify_preserved_structure,
    wrap_newly_headerless_3col_citation_rows,
)
from .config import HarnessAbort, PipelineConfig, StopReason
from .prompts import build_stage1_cards_prompt
from .stage0_prep import Stage0State


@dataclass
class Stage1Result:
    card_judgments: dict[str, dict[str, Any]] = field(default_factory=dict)
    edited_cards: list[str] = field(default_factory=list)
    created_cards: list[str] = field(default_factory=list)
    post_stage1_bundle: dict[str, Any] = field(default_factory=dict)
    pass2_citation_fix: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _CardWork:
    card_rel: str
    existing: str | None
    source_diffs: dict[str, str]
    anchors: list[dict[str, Any]]
    sidecar: dict[str, Any]
    judgment_refs: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Stage1Inputs:
    cfg: PipelineConfig
    stage0: Stage0State
    bridge: InProcessARBridge
    client: BatchModelClient
    draft: HandoffDraft
    provenance: ProvenanceLedger


@dataclass(frozen=True, slots=True)
class _Stage1Context:
    cfg: PipelineConfig
    stage0: Stage0State
    bridge: InProcessARBridge
    client: BatchModelClient
    draft: HandoffDraft
    provenance: ProvenanceLedger
    result: Stage1Result
    card_calls: dict[str, CallRecord]

    @property
    def strip_roots(self) -> tuple[str, ...]:
        return (str(self.cfg.code_root), str(self.cfg.memory_root), str(self.cfg.out_dir))


def _as_card_rel(path: str) -> str:
    cleaned = path.strip().lstrip("/")
    if not cleaned:
        return ""
    return cleaned if cleaned.startswith("onboarding/") else f"onboarding/{cleaned}"


def _uncovered_hunk_path(item: Any) -> str:
    if not isinstance(item, Mapping) or item.get("satisfiedBy"):
        return ""
    if item.get("coverageState") != "uncovered":
        return ""
    admits = item.get("admits")
    if not isinstance(admits, Sequence) or "onboarding_trace" not in admits:
        return ""
    return str(item.get("path") or "").strip()


def _collect_uncovered_trace_paths(
    bundle: Mapping[str, Any], worklist_items: Sequence[Any]
) -> list[str]:
    """Return unique source paths needing an ``onboarding:<path>`` row (1 item per file)."""
    hunk_paths = [
        p for item in (bundle.get("unexplainedHunks") or ()) if (p := _uncovered_hunk_path(item))
    ]
    wl_dicts = [it for it in worklist_items if isinstance(it, Mapping)]
    ans_paths = [
        subj.removeprefix("onboarding:").strip()
        for subj in sorted(answering_trace_subjects(wl_dicts))
        if subj.startswith("onboarding:")
    ]
    return list(dict.fromkeys(p for p in (*hunk_paths, *ans_paths) if p))


def _collect_ref_by_card(obligations: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    raw_refs = obligations.get("referenceAnchors")
    ref_anchors: Mapping[str, Any] = raw_refs if isinstance(raw_refs, Mapping) else {}
    ref_by_card: dict[str, dict[str, Any]] = {}
    for entry in ref_anchors.get("bySidecar") or ():
        if not isinstance(entry, dict):
            continue
        doc = str(entry.get("document") or "").strip()
        has_judgment = int(entry.get("judgmentCount") or 0) > 0 or bool(
            entry.get("judgmentAnchors")
        )
        if doc and has_judgment:
            ref_by_card[_as_card_rel(doc)] = entry
    return ref_by_card


def _trace_card_rel(item: Mapping[str, Any]) -> str:
    raw_facts = item.get("facts")
    facts: Mapping[str, Any] = raw_facts if isinstance(raw_facts, Mapping) else {}
    rel = str(facts.get("cardPath") or facts.get("onboardingFile") or "").strip()
    if rel:
        return _as_card_rel(rel)
    subj = str(item.get("subject") or "").removeprefix("onboarding:")
    if not subj:
        return ""
    return _as_card_rel(f"{subj}.md" if not subj.endswith(".md") else subj)


def collect_stage1_targets(
    bundle: Mapping[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    trace_by_card: dict[str, dict[str, Any]] = {}
    raw_obs = bundle.get("obligations")
    obligations: Mapping[str, Any] = raw_obs if isinstance(raw_obs, Mapping) else {}
    worklist_items = list(obligations.get("worklistItems") or ())
    for item in worklist_items:
        if (
            isinstance(item, dict)
            and item.get("kind") == "onboarding_trace"
            and not item.get("satisfiedBy")
        ):
            rel = _trace_card_rel(item)
            if rel:
                trace_by_card[rel] = item
    for path in _collect_uncovered_trace_paths(bundle, worklist_items):
        rel = _as_card_rel(f"{path}.md")
        if rel and rel not in trace_by_card:
            trace_by_card[rel] = {
                "kind": "onboarding_trace",
                "subject": f"onboarding:{path}",
                "facts": {"sourceFile": path, "cardPath": rel},
            }
    return trace_by_card, _collect_ref_by_card(obligations)


def _ref_sort_key(ref: str) -> tuple[int, int, str]:
    s = ref.strip()
    return (0, int(s), s) if s.isdigit() else (1, 0, s)


def _anchor_ref_num(anchor: Mapping[str, Any]) -> str:
    for k in ("ref", "refNum", "reference"):
        if anchor.get(k) is not None and str(anchor[k]).strip():
            return str(anchor[k]).strip()
    fld = str(anchor.get("field") or "")
    if fld.startswith("references.") and len(parts := fld.split(".")) > 1 and parts[1]:
        return parts[1]
    return ""


def _stale_judgment_ref_nums(work: _CardWork) -> set[str]:
    """Return all non-current judgment reference numbers (union of anchors + judgmentRefs)."""
    current_refs: set[str] = set()
    stale_refs: set[str] = set()
    for a in work.anchors:
        if not isinstance(a, Mapping):
            continue
        ref = _anchor_ref_num(a)
        if not ref:
            continue
        if str(a.get("state") or "").strip().lower() == "current":
            current_refs.add(ref)
        else:
            stale_refs.add(ref)
    for ref in work.judgment_refs:
        if ref and ref not in current_refs:
            stale_refs.add(ref)
    return stale_refs


def _judgment_ref_nums(work: _CardWork) -> set[str]:
    nums = {str(k) for k in work.sidecar} | set(work.judgment_refs)
    for a in work.anchors:
        if isinstance(a, Mapping) and (ref := _anchor_ref_num(a)):
            nums.add(ref)
    return nums


def _is_three_col_table_row_with_ref(line: str, ref_token: str) -> bool:
    stripped = line.strip()
    if not (stripped.startswith("|") and stripped.endswith("|") and ref_token in stripped):
        return False
    cells = [c.strip() for c in stripped.strip("|").split("|")]
    return len(cells) >= 3 and not all(set(c) <= {"-", ":", " "} for c in cells)


def _check_stale_refs_resolved(
    updated_text: str | None, stale_refs: set[str], withdrawn: set[str]
) -> str | None:
    text = updated_text or ""
    lines = text.splitlines()
    for ref in sorted(stale_refs):
        token = f"[{ref}]"
        if ref in withdrawn:
            if token in text:
                return (
                    f"stale reference {token} listed in withdrawn_refs still appears in card text"
                )
        elif not any(_is_three_col_table_row_with_ref(ln, token) for ln in lines):
            return (
                f"stale R198.1 reference {token} must be re-cited as a blank-line-surrounded "
                "3-column `| Finding | Anchor | Source |` table row keeping "
                f"{token} (or removed everywhere and listed in withdrawn_refs)"
            )
    return None


def _card_payload(
    work: _CardWork,
    *,
    use_shared: bool,
    shared_files: frozenset[str],
    stale_ref_nums: Sequence[str] | None = None,
) -> dict[str, Any]:
    diffs = {
        fp: (
            f"<see LEAF SHARED CONTEXT diff for {fp}>"
            if use_shared and fp in shared_files
            else text
        )
        for fp, text in sorted(work.source_diffs.items())
    }
    stale_list = (
        list(stale_ref_nums)
        if stale_ref_nums is not None
        else sorted(_stale_judgment_ref_nums(work), key=_ref_sort_key)
    )
    return {
        "id": work.card_rel,
        "card_rel": work.card_rel,
        "is_new_card": work.existing is None,
        "must_use_targeted_hunks": requires_targeted_edits(work.existing),
        "existing_markdown": work.existing,
        "source_diffs": diffs,
        "stale_ref_nums": stale_list,
        "judgment_anchors": work.anchors,
        "sidecar_references": work.sidecar,
    }


def _find_item(parsed: Mapping[str, Any], target_id: str) -> dict[str, Any] | None:
    items = parsed.get("items")
    if not isinstance(items, list):
        return None
    return next(
        (x for x in items if isinstance(x, dict) and str(x.get("id") or "") == target_id), None
    )


def _log_bracketed_withdrawn(
    card_rel: str, decision: Mapping[str, Any], provenance: ProvenanceLedger
) -> None:
    _, bracketed = normalize_withdrawn_refs(decision.get("withdrawn_refs"))
    if bracketed:
        provenance.deterministic_alignments.append(
            {
                "kind": "normalize_withdrawn_ref_brackets",
                "card": card_rel,
                "raw": bracketed,
            }
        )


@dataclass(frozen=True, slots=True)
class _CardEditOpts:
    withdrawn: set[str]
    wrap_headerless_on_retry: bool
    code_root: Path | None


def validate_card_decision(
    existing_text: str | None,
    decision: Mapping[str, Any],
    *,
    wrap_headerless_on_retry: bool = False,
    required_stale_refs: set[str] | None = None,
    code_root: Path | None = None,
) -> CardEditOutcome:
    action = str(decision.get("action") or "keep").strip().lower()
    stale = required_stale_refs or set()
    if action == "keep":
        if stale:
            return CardEditOutcome(
                False,
                False,
                error=(
                    f"action='keep' refused: card has blocking stale R198.1 reference(s) "
                    f"{sorted(stale)}; re-cite each as a 3-column table row or withdraw it"
                ),
            )
        return CardEditOutcome(True, False, updated_text=existing_text)
    withdrawn, _ = normalize_withdrawn_refs(decision.get("withdrawn_refs"))
    opts = _CardEditOpts(withdrawn, wrap_headerless_on_retry, code_root)
    outcome = _run_card_edit(existing_text, decision, action, opts)
    if not outcome.ok or not stale:
        return outcome
    if not outcome.changed:
        return CardEditOutcome(
            False, False, error=f"edit produced no change for stale R198.1 refs {sorted(stale)}"
        )
    if err := _check_stale_refs_resolved(outcome.updated_text, stale, withdrawn):
        return CardEditOutcome(False, False, error=err)
    return outcome


def _run_card_edit(
    existing_text: str | None,
    decision: Mapping[str, Any],
    action: str,
    opts: _CardEditOpts,
) -> CardEditOutcome:
    raw_hunks = decision.get("targeted_hunks")
    if isinstance(raw_hunks, list) and raw_hunks and existing_text is not None:
        return _validate_hunks(existing_text, raw_hunks, opts)
    full_md = decision.get("full_markdown")
    if isinstance(full_md, str) and full_md.strip():
        return apply_full_card_write(
            existing_text,
            full_md,
            allowed_withdrawn_markers=opts.withdrawn,
            code_root=opts.code_root,
        )
    return CardEditOutcome(
        False, False, error=f"action={action!r} supplied neither targeted_hunks nor full_markdown"
    )


def _validate_hunks(
    existing_text: str, raw_hunks: list[Any], opts: _CardEditOpts
) -> CardEditOutcome:
    hunks = [
        TargetedEditHunk(str(h.get("find") or ""), str(h.get("replace") or ""))
        for h in raw_hunks
        if isinstance(h, Mapping)
    ]
    outcome = apply_targeted_hunks(
        existing_text,
        hunks,
        allowed_withdrawn_markers=opts.withdrawn,
        code_root=opts.code_root,
    )
    if (
        outcome.ok
        or not opts.wrap_headerless_on_retry
        or not (outcome.error and "lack a blank line" in outcome.error)
    ):
        return outcome
    cand = existing_text
    for h in hunks:
        if h.find and cand.count(h.find) == 1:
            cand = cand.replace(h.find, h.replace, 1)
    wrapped, count = wrap_newly_headerless_3col_citation_rows(existing_text, cand)
    if count <= 0:
        return outcome
    return verify_preserved_structure(
        existing_text,
        wrapped,
        allowed_withdrawn_markers=opts.withdrawn,
        code_root=opts.code_root,
    )


def _commit_card_outcome(
    memory_root: Path,
    work: _CardWork,
    ans: Mapping[str, Any],
    outcome: CardEditOutcome,
    result: Stage1Result,
) -> None:
    if outcome.changed and outcome.updated_text is not None:
        target = resolve_confined_card_path(memory_root, work.card_rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(outcome.updated_text, encoding="utf-8")
        if work.existing is None:
            result.created_cards.append(work.card_rel)
        if work.card_rel not in result.edited_cards:
            result.edited_cards.append(work.card_rel)
    result.card_judgments[work.card_rel] = {
        "action": str(ans.get("action") or ("update" if outcome.changed else "keep")),
        "behavior_changed": bool(ans.get("behavior_changed")),
        "summary": str(ans.get("summary") or ""),
    }


def citation_fix_clean(reply: Mapping[str, Any]) -> bool:
    return bool(reply.get("ok")) and not any(
        reply.get(k)
        for k in ("refused", "unresolved", "unresolvedTargets", "unreadableSidecars", "stale")
    )


def _onboarding_relative_docs(edited_cards: Sequence[str]) -> list[str]:
    return [c.strip().lstrip("/").removeprefix("onboarding/") for c in edited_cards if c.strip()]


_DRY_RUN_AUTHORING_FAILURE_KEYS: tuple[str, ...] = (
    "refused",
    "unresolved",
    "unresolvedTargets",
    "unreadableSidecars",
)
_CITATION_FIX_FAILURE_KEYS: tuple[str, ...] = (*_DRY_RUN_AUTHORING_FAILURE_KEYS, "stale")


def _dry_run_authoring_clean(reply: Mapping[str, Any]) -> bool:
    """On dry_run=True check ONLY authoring errors (NEVER stale, which reads pre-rewrite sidecars)."""
    return not any(reply.get(k) for k in _DRY_RUN_AUTHORING_FAILURE_KEYS)


def _sidecar_unresolved_targets(memory_root: Path, card_rel: str) -> set[tuple[str, str]]:
    """Structurally read all ``kind == 'unresolved'`` ``(ref_num, text)`` pairs from a sidecar."""
    sidecar = (memory_root / "onboarding" / card_rel.removeprefix("onboarding/")).with_suffix(
        ".json"
    )
    if not sidecar.is_file():
        return set()
    try:
        doc = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    refs = doc.get("references") if isinstance(doc, Mapping) else None
    if not isinstance(refs, Mapping):
        return set()
    found: set[tuple[str, str]] = set()
    for ref_num, entry in refs.items():
        if not isinstance(entry, Mapping):
            continue
        for target in entry.get("targets") or ():
            if isinstance(target, Mapping) and str(target.get("kind") or "") == "unresolved":
                found.add((str(ref_num), str(target.get("text") or "")))
    return found


def _augment_new_unresolved(
    reply: Mapping[str, Any],
    memory_root: Path,
    edited_cards: Sequence[str],
    pre_unresolved: Mapping[str, set[tuple[str, str]]],
) -> dict[str, Any]:
    """Enforce unresolved-target monotonicity across edited sidecars after dry_run=False."""
    augmented = dict(reply)
    extra: list[dict[str, Any]] = []
    for card_rel in edited_cards:
        before = pre_unresolved.get(card_rel, set())
        after = _sidecar_unresolved_targets(memory_root, card_rel)
        for ref_num, text in sorted(after - before):
            extra.append(
                {
                    "card": card_rel,
                    "ref": ref_num,
                    "text": text,
                    "reason": (
                        f"newly introduced R22.3 unresolved target in [{ref_num}]: {text!r}; "
                        "re-cite with a bare repo-relative Source path (no code:/memory:/task: prefix)"
                    ),
                }
            )
    if extra:
        augmented["unresolvedTargets"] = [*list(augmented.get("unresolvedTargets") or ()), *extra]
        augmented["ok"] = False
    return augmented


def _card_match_tokens(card_rel: str) -> tuple[str, ...]:
    rel = card_rel.strip().lstrip("/").removeprefix("onboarding/")
    json_rel = f"{rel.removesuffix('.md')}.json"
    return (f"onboarding/{rel}", rel, f"onboarding/{json_rel}", json_rel)


def _matching_failure_entries(
    reply: Mapping[str, Any],
    card_rel: str,
    keys: Sequence[str] = _CITATION_FIX_FAILURE_KEYS,
) -> dict[str, list[Any]]:
    tokens = _card_match_tokens(card_rel)
    scoped: dict[str, list[Any]] = {}
    for key in keys:
        entries = reply.get(key)
        if not isinstance(entries, list):
            continue
        matched = [e for e in entries if any(tok in str(e) for tok in tokens)]
        if matched:
            scoped[key] = matched
    return scoped


def _failing_pass2_cards(
    reply: Mapping[str, Any],
    edited_cards: Sequence[str],
    keys: Sequence[str] = _CITATION_FIX_FAILURE_KEYS,
) -> list[str]:
    failing = [c for c in edited_cards if _matching_failure_entries(reply, c, keys)]
    return failing or list(edited_cards)


def _stale_refs_from_entries(entries: Sequence[Any]) -> list[str]:
    refs = {r for entry in entries if isinstance(entry, Mapping) and (r := _anchor_ref_num(entry))}
    return sorted(refs, key=_ref_sort_key)


def _card_fix_excerpt(
    reply: Mapping[str, Any],
    card_rel: str,
    last_err: str,
    keys: Sequence[str] = _CITATION_FIX_FAILURE_KEYS,
) -> str:
    scoped = _matching_failure_entries(reply, card_rel, keys)
    summary: dict[str, Any] = {}
    for key, entries in scoped.items():
        if key == "stale":
            summary["stale"] = {
                "count": len(entries),
                "stale_ref_nums": _stale_refs_from_entries(entries),
                "sample": entries[:5],
            }
        else:
            summary[key] = entries
    text = json.dumps(
        summary or {k: reply.get(k) for k in keys if reply.get(k)},
        ensure_ascii=False,
    )
    return f"{text}\nPrevious edit error: {last_err}" if last_err else text


@dataclass(frozen=True, slots=True)
class _Pass2RepairRound:
    reply: Mapping[str, Any]
    last_err_by_card: dict[str, str]
    retry_idx: int
    keys: Sequence[str]


def _repair_failing_cards(
    ctx: _Stage1Context,
    works: Mapping[str, _CardWork],
    rnd: _Pass2RepairRound,
) -> None:
    for card_rel in _failing_pass2_cards(rnd.reply, ctx.result.edited_cards, rnd.keys):
        scoped = _matching_failure_entries(rnd.reply, card_rel, rnd.keys)
        excerpt = _card_fix_excerpt(
            rnd.reply, card_rel, rnd.last_err_by_card.get(card_rel, ""), rnd.keys
        )
        err = _repair_one_pass2_card(ctx, works[card_rel], scoped, excerpt, rnd.retry_idx)
        if err:
            rnd.last_err_by_card[card_rel] = err
        else:
            rnd.last_err_by_card.pop(card_rel, None)


def _pass2_preflight_authoring(
    ctx: _Stage1Context,
    works: Mapping[str, _CardWork],
    docs: list[str],
    last_err_by_card: dict[str, str],
    remaining_rounds: list[int],
) -> None:
    """Run dry_run=True FIRST checking ONLY authoring errors under a linear shared round budget."""
    preflight = ctx.bridge.citation_fix(documents=docs, dry_run=True)
    if _dry_run_authoring_clean(preflight):
        return
    total_budget = ctx.cfg.max_card_repair_rounds
    while remaining_rounds[0] > 0:
        remaining_rounds[0] -= 1
        retry_idx = total_budget - remaining_rounds[0]
        _repair_failing_cards(
            ctx,
            works,
            _Pass2RepairRound(
                preflight, last_err_by_card, retry_idx, _DRY_RUN_AUTHORING_FAILURE_KEYS
            ),
        )
        preflight = ctx.bridge.citation_fix(documents=docs, dry_run=True)
        if _dry_run_authoring_clean(preflight):
            return
    last_err = "; ".join(f"{c}: {e}" for c, e in sorted(last_err_by_card.items()))
    detail = f"; last edit error: {last_err}" if last_err else ""
    raise HarnessAbort(
        StopReason.ANCHOR_RETRY_EXHAUSTED,
        f"Pass-2 dry_run citation_fix authoring failed after {ctx.cfg.max_card_repair_rounds} "
        f"repair rounds{detail}",
    )


def _pass2_fix_and_repair(
    ctx: _Stage1Context,
    works: Mapping[str, _CardWork],
    pre_unresolved: Mapping[str, set[tuple[str, str]]] | None = None,
) -> dict[str, Any]:
    docs = _onboarding_relative_docs(ctx.result.edited_cards)
    baseline_unresolved = pre_unresolved or {}
    last_err_by_card: dict[str, str] = {}
    remaining_rounds = [ctx.cfg.max_card_repair_rounds]
    _pass2_preflight_authoring(ctx, works, docs, last_err_by_card, remaining_rounds)
    reply = _augment_new_unresolved(
        ctx.bridge.citation_fix(documents=docs, dry_run=False),
        ctx.cfg.memory_root,
        ctx.result.edited_cards,
        baseline_unresolved,
    )
    if citation_fix_clean(reply):
        return reply
    total_budget = ctx.cfg.max_card_repair_rounds
    while remaining_rounds[0] > 0:
        remaining_rounds[0] -= 1
        retry_idx = total_budget - remaining_rounds[0]
        _repair_failing_cards(
            ctx,
            works,
            _Pass2RepairRound(reply, last_err_by_card, retry_idx, _CITATION_FIX_FAILURE_KEYS),
        )
        _pass2_preflight_authoring(ctx, works, docs, last_err_by_card, remaining_rounds)
        reply = _augment_new_unresolved(
            ctx.bridge.citation_fix(documents=docs, dry_run=False),
            ctx.cfg.memory_root,
            ctx.result.edited_cards,
            baseline_unresolved,
        )
        if citation_fix_clean(reply):
            return reply
    last_repair_err = "; ".join(f"{c}: {e}" for c, e in sorted(last_err_by_card.items()))
    detail = f"; last edit error: {last_repair_err}" if last_repair_err else ""
    raise HarnessAbort(
        StopReason.ANCHOR_RETRY_EXHAUSTED,
        f"Pass-2 citation_fix failed after {ctx.cfg.max_card_repair_rounds} repair rounds{detail}",
    )


def _repair_one_pass2_card(
    ctx: _Stage1Context,
    base: _CardWork,
    scoped: Mapping[str, list[Any]],
    excerpt: str,
    retry_idx: int,
) -> str | None:
    target = resolve_confined_card_path(ctx.cfg.memory_root, base.card_rel)
    running = target.read_text(encoding="utf-8") if target.is_file() else None
    stale_refs = _stale_refs_from_entries(scoped.get("stale") or ())
    chunks = (
        chunk_stale_refs(stale_refs, max_output_tokens=ctx.client.default_max_tokens)
        if len(stale_refs) > max_stale_refs_per_chunk(ctx.client.default_max_tokens)
        else [stale_refs]
    )
    changed_any = False
    for c_idx, chunk in enumerate(chunks, start=1):
        sidecar = (
            _load_sidecar_refs(ctx.cfg.memory_root, base.card_rel, chunk) if chunk else base.sidecar
        )
        payload = _card_payload(
            _CardWork(
                base.card_rel, running, base.source_diffs, base.anchors, sidecar, tuple(chunk)
            ),
            use_shared=False,
            shared_files=frozenset(),
            stale_ref_nums=chunk,
        )
        label = (
            f"{base.card_rel}#r{retry_idx}_c{c_idx}"
            if len(chunks) > 1
            else f"{base.card_rel}#r{retry_idx}"
        )
        call = ctx.client.call_json(
            phase="stage1_citation_repair",
            slice_label=label,
            user_prompt=build_stage1_cards_prompt(
                [payload],
                chunk_refs=chunk or None,
                retry_error=f"Pass-2 citation_fix refused: {excerpt}",
                strip_roots=ctx.strip_roots,
            ),
            use_shared_prefix=False,
        )
        ans = _find_item(call.parsed_json, base.card_rel) or {}
        out = validate_card_decision(
            running,
            ans,
            wrap_headerless_on_retry=True,
            required_stale_refs=set(chunk) if chunk else None,
            code_root=ctx.cfg.code_root,
        )
        if not out.ok:
            return out.error or "card repair validation failed"
        _log_bracketed_withdrawn(base.card_rel, ans, ctx.provenance)
        if out.changed and out.updated_text is not None:
            running = out.updated_text
            changed_any = True
    if changed_any and running is not None:
        target.write_text(running, encoding="utf-8")
    return None


def _relocate_edited_overviews(memory_root: Path, edited_cards: Sequence[str]) -> None:
    for card_rel in edited_cards:
        if not is_overview(card_rel):
            continue
        target = resolve_confined_card_path(memory_root, card_rel)
        if target.is_file():
            orig = target.read_text(encoding="utf-8")
            updated, moved = relocate_overview_r80_7_citations(orig)
            if moved > 0 and updated != orig:
                target.write_text(updated, encoding="utf-8")


def _card_sidecar_rel(card_rel: str) -> str:
    return Path(card_rel).with_suffix(".json").as_posix()


def _read_card_pair_bytes(memory_root: Path, card_rel: str) -> tuple[bytes | None, bytes | None]:
    md = resolve_confined_card_path(memory_root, card_rel)
    sc = md.with_suffix(".json")
    return (
        md.read_bytes() if md.is_file() else None,
        sc.read_bytes() if sc.is_file() else None,
    )


def _git_show_bytes(memory_root: Path, ref: str, rel: str) -> bytes | None:
    proc = subprocess.run(
        ["git", "-C", str(memory_root), "show", f"{ref}:{rel}"],
        capture_output=True,
        check=False,
        timeout=30,
    )
    return proc.stdout if proc.returncode == 0 else None


def _post_bundle_counted_map(bundle: Mapping[str, Any]) -> dict[str, bool]:
    raw_obs = bundle.get("obligations")
    obligations: Mapping[str, Any] = raw_obs if isinstance(raw_obs, Mapping) else {}
    out: dict[str, bool] = {}
    for item in obligations.get("worklistItems") or ():
        if not isinstance(item, Mapping) or item.get("kind") != "onboarding_trace":
            continue
        subj = str(item.get("subject") or "").strip()
        facts = item.get("facts")
        if subj and isinstance(facts, Mapping) and isinstance(facts.get("countedChange"), bool):
            out[subj] = facts["countedChange"]
    return out


def _fallback_card_counted_change(
    ctx: _Stage1Context,
    card_rel: str,
    pre_bytes: tuple[bytes | None, bytes | None] | None,
) -> bool:
    sidecar_rel = _card_sidecar_rel(card_rel)
    cand_md, cand_sc = _read_card_pair_bytes(ctx.cfg.memory_root, card_rel)
    if (ctx.cfg.memory_root / ".git").exists():
        base_md = _git_show_bytes(ctx.cfg.memory_root, "HEAD", card_rel)
        base_sc = _git_show_bytes(ctx.cfg.memory_root, "HEAD", sidecar_rel)
    else:
        base_md, base_sc = pre_bytes or (None, None)
    return counted_change(
        {card_rel: base_md, sidecar_rel: base_sc},
        {card_rel: cand_md, sidecar_rel: cand_sc},
        card_rel,
        sidecar_rel,
    )


def _resolve_onboarding_disposition(
    ctx: _Stage1Context,
    subj: str,
    card_rel: str,
    post_counted: Mapping[str, bool],
    pre_card_bytes: Mapping[str, tuple[bytes | None, bytes | None]],
) -> str:
    if card_rel not in ctx.result.edited_cards:
        return "no_impact"
    counted = post_counted.get(subj)
    if counted is None:
        counted = _fallback_card_counted_change(ctx, card_rel, pre_card_bytes.get(card_rel))
    if counted:
        return "updated"
    ctx.provenance.deterministic_alignments.append(
        {"kind": "uncounted_card_edit_to_no_impact", "subject": subj, "card": card_rel}
    )
    return "no_impact"


def _emit_onboarding_traces(
    ctx: _Stage1Context,
    pre_card_bytes: Mapping[str, tuple[bytes | None, bytes | None]] | None = None,
    *,
    trace_by_card: Mapping[str, Mapping[str, Any]] | None = None,
) -> None:
    traces = (
        trace_by_card if trace_by_card is not None else collect_stage1_targets(ctx.stage0.bundle)[0]
    )
    post_counted = _post_bundle_counted_map(ctx.result.post_stage1_bundle)
    pre_map = pre_card_bytes or {}
    for card_rel, item in sorted(traces.items()):
        if item.get("satisfiedBy"):
            continue
        subj = str(item.get("subject") or "").strip()
        call = ctx.card_calls.get(card_rel)
        if subj and call is not None:
            disp = _resolve_onboarding_disposition(ctx, subj, card_rel, post_counted, pre_map)
            reason = str(
                ctx.result.card_judgments.get(card_rel, {}).get("summary") or f"Card {disp}."
            )
            register_emitted(
                ctx.draft,
                ctx.provenance,
                EmittedBatch(
                    history_rows=[{"subject": subj, "disposition": disp, "reason": reason}]
                ),
                CallOrigin(call.call_id, "stage1_cards", call.prompt_sha256, call.reasoning_text),
            )


def _load_sidecar_refs(memory_root: Path, card_rel: str, numbers: list[str]) -> dict[str, Any]:
    if not numbers:
        return {}
    sidecar = (memory_root / "onboarding" / card_rel.removeprefix("onboarding/")).with_suffix(
        ".json"
    )
    if not sidecar.is_file():
        return {}
    try:
        refs = json.loads(sidecar.read_text(encoding="utf-8")).get("references")
    except (OSError, json.JSONDecodeError, AttributeError):
        return {}
    return {n: refs[n] for n in numbers if isinstance(refs, dict) and n in refs}


def _card_source_diffs(
    card_rel: str, trace: dict[str, Any] | None, ref: dict[str, Any] | None, stage0: Stage0State
) -> dict[str, str]:
    paths: set[str] = {card_rel.removeprefix("onboarding/").removesuffix(".md")}
    if trace and isinstance(trace.get("facts"), dict) and trace["facts"].get("sourceFile"):
        paths.add(str(trace["facts"]["sourceFile"]))
    if ref and ref.get("sourceFile"):
        paths.add(str(ref["sourceFile"]))
    return {p: stage0.file_diffs[p] for p in sorted(paths) if p in stage0.file_diffs}
