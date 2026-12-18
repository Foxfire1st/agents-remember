"""Stage 3 coherence preparation, regular-file evidenceRef validation, publish, and repair."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.application.curation_pipeline.backends.token_gate import count_tokens
from agents_remember.errors import CuratorCoherenceError
from agents_remember.models.lifecycles.curator_coherence import CuratorCoherenceJudgment
from agents_remember.worktrees.integration.closeout.curator_coherence_paths import (
    resolve_curator_evidence_ref,
)

from .batching import OUTPUT_TOKENS_COHERENCE, DualBoundSpec, pack_batches
from .config import HarnessAbort, StopReason, emit_pipeline_event
from .prompts import CURATOR_DISPOSITIONS, build_stage3_coherence_prompt, compact_json
from .stage3_rejudge import _extract_reply_problems, _Stage3Context

TupleKey = tuple[str, str, str]
_REQUIRED_COHERENCE_KEYS = ("sourceFile", "onboardingFile", "classification", "disposition")
_VALID_CURATOR_DISPOSITIONS = frozenset(CURATOR_DISPOSITIONS)


@dataclass(frozen=True, slots=True)
class _CoherenceEnv:
    changed_mem: list[str]
    summaries: dict[str, Any]
    attempt_round: int = 1


def _run_coherence(ctx: _Stage3Context, *, attempt_round: int = 1) -> None:
    prep = ctx.bridge.curator_coherence(
        {"action": "prepare", "contract_path": str(ctx.cfg.contract_path)}
    )
    ctx.result.coherence_prepare = prep
    candidates, binding = _extract_coherence_candidates(prep)
    ctx.result.coherence_candidates = len(candidates)
    coh = _CoherenceEnv(
        changed_mem=_changed_memory_files(ctx.cfg.memory_root),
        summaries={
            "edited_cards": ctx.stage1.edited_cards,
            "invariant_dispositions": {
                k: v.get("disposition") for k, v in ctx.stage2.invariant_outcomes.items()
            },
        },
        attempt_round=attempt_round,
    )
    judgments = _judge_coherence_batches(ctx, candidates, coh)
    ctx.result.coherence_judgments = len(judgments)
    ctx.result.coherence_publish = _publish_coherence(ctx, coh, candidates, judgments, binding)
    validate = ctx.bridge.curator_coherence(
        {"action": "validate", "contract_path": str(ctx.cfg.contract_path)}
    )
    ctx.result.coherence_validate = validate
    passed = bool(
        validate.get("ok")
        and validate.get("state") == "valid"
        and validate.get("closeoutReady") is True
    )
    emit_pipeline_event(
        getattr(ctx.cfg, "event_sink", None),
        "gate_checked",
        gate="curator_coherence",
        ok=passed,
        candidates=len(candidates),
        judgments=len(judgments),
    )
    if not passed:
        raise HarnessAbort(
            StopReason.MQC_REPAIR_EXHAUSTED,
            f"curator_coherence(validate) failed: {json.dumps(validate)[:500]}",
        )


def _extract_coherence_candidates(prep: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str]:
    if not prep.get("ok") or prep.get("state") != "prepared":
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"curator_coherence(prepare) refused: {prep}"
        )
    binding, path = (
        str(prep.get("preparedBindingDigest") or ""),
        str(prep.get("candidatesPath") or ""),
    )
    if not binding or not path or not Path(path).is_file():
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"curator_coherence(prepare) lacked binding or candidatesPath: {prep}",
        )
    return list(
        (json.loads(Path(path).read_text(encoding="utf-8"))).get("candidates") or ()
    ), binding


def _judge_coherence_batches(
    ctx: _Stage3Context,
    candidates: list[dict[str, Any]],
    coh: _CoherenceEnv,
) -> list[dict[str, Any]]:
    if not candidates:
        return []
    sys_tok = count_tokens(str(getattr(ctx.client, "system_prompt", "") or ""))
    overhead = (
        sys_tok
        + count_tokens(
            build_stage3_coherence_prompt(
                [],
                changed_memory_files=coh.changed_mem,
                summaries=coh.summaries,
                strip_roots=ctx.strip_roots,
            )
        )
        + 256
    )
    batches = pack_batches(
        candidates,
        render_item=compact_json,
        spec=DualBoundSpec(
            ctx.client.prompt_budget,
            overhead,
            ctx.client.default_max_tokens,
            OUTPUT_TOKENS_COHERENCE,
            max(1, ctx.client.max_items_per_batch),
            "stage3_coherence",
        ),
    )
    valid: dict[TupleKey, dict[str, Any]] = {}
    for idx, batch in enumerate(batches, start=1):
        _judge_one_coherence_batch(ctx, coh, f"batch{idx}_of_{len(batches)}", batch, valid)
    ordered = [valid[_tuple_key(c)] for c in candidates if _tuple_key(c) in valid]
    if len(ordered) != len(candidates):
        raise HarnessAbort(
            StopReason.MQC_REPAIR_EXHAUSTED,
            f"coherence covered {len(ordered)}/{len(candidates)} candidates",
        )
    return ordered


def _validate_coherence_evidence_ref(contract: Any, ref: str) -> str | None:
    """Validate ``evidenceRef`` via AR's resolver; return verbatim error + optional hint only."""
    if contract is None:
        return None
    try:
        resolve_curator_evidence_ref(contract, ref)
    except CuratorCoherenceError as exc:
        hint = ""
        if ref.startswith("memory:") and not ref.startswith("memory:onboarding/"):
            rel = ref.removeprefix("memory:").lstrip("/")
            candidate_ref = f"memory:onboarding/{rel}"
            try:
                resolve_curator_evidence_ref(contract, candidate_ref)
            except CuratorCoherenceError:
                pass
            else:
                hint = f" (did you mean {candidate_ref}?)"
        return f"{exc}{hint}"
    return None


def _judge_one_coherence_batch(
    ctx: _Stage3Context,
    coh: _CoherenceEnv,
    label: str,
    batch: list[dict[str, Any]],
    valid: dict[TupleKey, dict[str, Any]],
) -> None:
    expected = {_tuple_key(c) for c in batch}
    contract = getattr(ctx.bridge, "contract", None)
    call = ctx.client.call_json(
        phase="stage3_coherence",
        slice_label=label,
        user_prompt=build_stage3_coherence_prompt(
            batch,
            changed_memory_files=coh.changed_mem,
            summaries=coh.summaries,
            strip_roots=ctx.strip_roots,
        ),
        use_shared_prefix=False,
    )
    ref_errors = _absorb_judgments(call.parsed_json, expected, valid, contract=contract)
    missing = [c for c in batch if _tuple_key(c) not in valid]
    if missing:
        refusal: dict[str, Any] = {"missing": len(missing)}
        if ref_errors:
            refusal["invalid_evidence_refs"] = ref_errors
        retry = ctx.client.call_json(
            phase="stage3_coherence_repair",
            slice_label=f"{label}_missing",
            user_prompt=build_stage3_coherence_prompt(
                missing,
                changed_memory_files=coh.changed_mem,
                summaries=coh.summaries,
                refusal=refusal,
                strip_roots=ctx.strip_roots,
            ),
            use_shared_prefix=False,
        )
        _absorb_judgments(retry.parsed_json, expected, valid, contract=contract)


def _normalize_judgment(row: Mapping[str, Any]) -> dict[str, Any] | None:
    if str(row.get("disposition") or "").strip() not in _VALID_CURATOR_DISPOSITIONS:
        return None
    try:
        validated = CuratorCoherenceJudgment.model_validate(
            {
                "sourceFile": row.get("sourceFile"),
                "onboardingFile": row.get("onboardingFile"),
                "classification": row.get("classification"),
                "disposition": row.get("disposition"),
                "rationale": row.get("rationale"),
                "evidenceRef": row.get("evidenceRef"),
            }
        )
    except Exception:
        return None
    return validated.model_dump()


def _absorb_judgments(
    parsed: Mapping[str, Any],
    expected: set[TupleKey],
    valid: dict[TupleKey, dict[str, Any]],
    *,
    contract: Any = None,
) -> list[dict[str, Any]]:
    ref_errors: list[dict[str, Any]] = []
    for row in parsed.get("judgments") or ():
        if not isinstance(row, dict) or (key := _tuple_key(row)) not in expected:
            continue
        clean = _normalize_judgment(row)
        if clean is None:
            continue
        if err := _validate_coherence_evidence_ref(contract, str(clean["evidenceRef"])):
            ref_errors.append(
                {
                    "candidate": list(key),
                    "evidenceRef": clean["evidenceRef"],
                    "error": err,
                }
            )
            continue
        valid[key] = clean
    return ref_errors


def _publish_coherence(
    ctx: _Stage3Context,
    coh: _CoherenceEnv,
    candidates: list[dict[str, Any]],
    judgments: list[dict[str, Any]],
    binding: str,
) -> dict[str, Any]:
    attempt_round = coh.attempt_round
    first_attempt = (
        "curated-attempt-1" if attempt_round <= 1 else f"curated-attempt-r{attempt_round}"
    )
    retry_attempt = (
        "curated-attempt-2" if attempt_round <= 1 else f"curated-attempt-r{attempt_round}-retry"
    )
    req = {
        "action": "publish",
        "contract_path": str(ctx.cfg.contract_path),
        "semantic_requirement_revision": f"{ctx.stage0.leaf_id}@v1",
        "delivery_attempt": first_attempt,
        "expected_prepared_binding_digest": binding,
        "judgments": judgments,
    }
    reply = ctx.bridge.curator_coherence(req)
    if reply.get("ok"):
        return reply
    repaired = _repair_publish_refusal(ctx, coh, candidates, judgments, reply)
    retry = ctx.bridge.curator_coherence(
        {**req, "delivery_attempt": retry_attempt, "judgments": repaired}
    )
    if not retry.get("ok"):
        raise HarnessAbort(
            StopReason.MQC_REPAIR_EXHAUSTED,
            f"curator_coherence(publish) refused: {json.dumps(retry)[:500]}",
        )
    return retry


def _repair_publish_refusal(
    ctx: _Stage3Context,
    coh: _CoherenceEnv,
    candidates: list[dict[str, Any]],
    judgments: list[dict[str, Any]],
    reply: Mapping[str, Any],
) -> list[dict[str, Any]]:
    offending = _offending_judgments(judgments, reply, ctx.bridge.contract)
    if not offending:
        raise HarnessAbort(
            StopReason.MQC_REPAIR_EXHAUSTED,
            f"curator_coherence(publish) refused: {json.dumps(reply)[:500]}",
        )
    by_key = {_tuple_key(c): c for c in candidates}
    off_cands = [by_key[k] for k in {_tuple_key(j) for j in offending} if k in by_key]
    call = ctx.client.call_json(
        phase="stage3_coherence_publish_repair",
        slice_label="publish_retry",
        user_prompt=build_stage3_coherence_prompt(
            off_cands,
            changed_memory_files=coh.changed_mem,
            summaries=coh.summaries,
            refusal={
                "problems": _extract_reply_problems(reply),
                "summary": reply.get("summary"),
                "detail": reply.get("detail"),
                "error": reply.get("error"),
            },
            strip_roots=ctx.strip_roots,
        ),
        use_shared_prefix=False,
    )
    contract = getattr(ctx.bridge, "contract", None)
    repaired_by_key: dict[TupleKey, dict[str, Any]] = {}
    for row in call.parsed_json.get("judgments") or ():
        if (
            isinstance(row, dict)
            and (clean := _normalize_judgment(row)) is not None
            and _validate_coherence_evidence_ref(contract, str(clean["evidenceRef"])) is None
        ):
            repaired_by_key[_tuple_key(clean)] = clean
    return [repaired_by_key.get(_tuple_key(r), r) for r in judgments]


def _tuple_key(row: Mapping[str, Any]) -> TupleKey:
    return (
        str(row.get("sourceFile") or ""),
        str(row.get("onboardingFile") or ""),
        str(row.get("classification") or ""),
    )


def _offending_judgments(
    judgments: list[dict[str, Any]], reply: Mapping[str, Any], contract: Any
) -> list[dict[str, Any]]:
    text = json.dumps(reply, ensure_ascii=False)
    bad: list[dict[str, Any]] = []
    for j in judgments:
        ref = str(j.get("evidenceRef") or "")
        try:
            resolve_curator_evidence_ref(contract, ref)
            ok = True
        except CuratorCoherenceError:
            ok = False
        if not ok or (ref and ref in text):
            bad.append(j)
    return bad


def _changed_memory_files(memory_root: Path) -> list[str]:
    if not (memory_root / ".git").exists():
        return []
    proc = subprocess.run(
        ["git", "-C", str(memory_root), "status", "--porcelain", "-z"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if proc.returncode != 0:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"git status failed in memory root {memory_root}: {proc.stderr.strip()}",
        )
    tokens = proc.stdout.split("\0")
    changed: set[str] = set()
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if len(entry) < 4:
            continue
        status_xy, path_part = entry[:2], entry[3:]
        if path_part:
            changed.add(path_part)
        if "R" in status_xy or "C" in status_xy:
            idx += 1  # Skip original path token emitted after rename/copy destination.
    return sorted(changed)
