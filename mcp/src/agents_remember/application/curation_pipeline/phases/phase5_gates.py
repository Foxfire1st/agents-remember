"""Phase 5: pass the memory-quality gate and publish the curator-coherence record.

The quality gate is the repository's own check, not a second opinion: deterministic overview
citation relocation and fail-closed covers/card repairs run first, followed by bounded MQC
repair rounds under the disposition-flip ban. Once quality is eligible, the coherence lifecycle
prepares its candidates, the model judges every candidate, and publish plus validate must reach
``closeoutReady``.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents_remember.errors import CuratorCoherenceError
from agents_remember.worktrees.integration.closeout.curator_coherence_paths import (
    resolve_curator_evidence_ref,
)

from ..config import HarnessAbort, StopReason
from ..model_calls import ModelCallSpec
from ..phases.context import PhaseRun
from ..phases.phase1_cards import Phase1Result
from ..phases.phase2_knowledge import Phase2Result
from ..phases.phase5_repair import (
    P5RepairFeedback,
    run_p5_mqc_repair_round,
    try_p5_added_covers_guard,
    try_p5_non_r80_card_repair,
    try_p5_r80_7_relocation,
)
from ..prompt_requests import Phase5CoherenceRepairRequest, Phase5PublishRepairRequest
from ..prompts import (
    build_phase5_coherence_prompt,
    build_phase5_coherence_publish_repair_prompt,
    build_phase5_coherence_repair_prompt,
)

TupleKey = tuple[str, str, str]


@dataclass
class Phase5Result:
    """The quality gate's last answer and the coherence lifecycle's final states."""

    mqc: dict[str, Any] = field(default_factory=dict)
    mqc_repair_rounds: int = 0
    coherence_prepare: dict[str, Any] = field(default_factory=dict)
    coherence_publish: dict[str, Any] = field(default_factory=dict)
    coherence_validate: dict[str, Any] = field(default_factory=dict)
    candidate_count: int = 0
    judgment_count: int = 0


def run_phase5(
    run: PhaseRun,
    phase1: Phase1Result,
    phase2: Phase2Result,
    handoff_path: Path | None = None,
) -> Phase5Result:
    """Run the quality repair loop, then prepare, judge, publish and validate coherence."""

    result = Phase5Result()
    path = handoff_path or (run.cfg.out_dir / "handoff.json")
    _run_quality_gate(run, path, phase2, result)
    _run_coherence(run, phase1, phase2, result)
    return result


def _run_quality_gate(
    run: PhaseRun, path: Path, phase2: Phase2Result, result: Phase5Result
) -> None:
    feedback = P5RepairFeedback()
    mqc = _check_mqc(run, result)
    if _quality_eligible(mqc):
        return
    if try_p5_r80_7_relocation(run, mqc):
        mqc = _check_mqc(run, result)
        if _quality_eligible(mqc):
            return
    if try_p5_added_covers_guard(run, path, mqc):
        mqc = _check_mqc(run, result)
        if _quality_eligible(mqc):
            return
    for round_number in range(1, run.cfg.max_repair_rounds_p5 + 1):
        result.mqc_repair_rounds = round_number
        if not try_p5_non_r80_card_repair(run, mqc, round_number):
            run_p5_mqc_repair_round(run, path, phase2, mqc, (round_number, feedback))
        mqc = _check_mqc(run, result)
        if _quality_eligible(mqc):
            return
    raise HarnessAbort(
        StopReason.MQC_REPAIR_EXHAUSTED_P5,
        "the memory-quality gate still blocks after its repair rounds: "
        + json.dumps(result.mqc.get("blocking") or result.mqc)[:600],
    )


def _check_mqc(run: PhaseRun, result: Phase5Result) -> dict[str, Any]:
    mqc = run.bridge.memory_quality_check(
        repo_id=run.cfg.ar.repo_id, contract_path=str(run.cfg.contract_path)
    )
    result.mqc = mqc
    return mqc


def _knowledge_gate_passing(mqc: dict[str, Any]) -> bool:
    gate = mqc.get("knowledgeGateSummary") or mqc.get("knowledgeGate")
    if not gate:
        return True
    return (
        isinstance(gate, dict)
        and gate.get("state") == "pass"
        and int(gate.get("openItemCount") or 0) == 0
        and int(gate.get("violationCount") or 0) == 0
    )


def _quality_eligible(mqc: dict[str, Any]) -> bool:
    if int(mqc.get("blockingCount") or 0) != 0 or not _knowledge_gate_passing(mqc):
        return False
    return (
        str(mqc.get("qualityChecklistStatus") or "") == "ready-for-closeout"
        or mqc.get("ok") is True
    )


def _run_coherence(
    run: PhaseRun, phase1: Phase1Result, phase2: Phase2Result, result: Phase5Result
) -> None:
    prep = run.bridge.curator_coherence(
        {"action": "prepare", "contract_path": str(run.cfg.contract_path)}
    )
    result.coherence_prepare = prep
    candidates, binding_digest = _prepared_candidates(prep)
    result.candidate_count = len(candidates)
    judgments = _judge_candidates(run, phase1, phase2, candidates, result)
    result.coherence_publish = _publish(run, judgments, candidates, binding_digest)
    validate = run.bridge.curator_coherence(
        {"action": "validate", "contract_path": str(run.cfg.contract_path)}
    )
    result.coherence_validate = validate
    if not (
        validate.get("ok")
        and validate.get("state") == "valid"
        and validate.get("closeoutReady") is True
    ):
        raise HarnessAbort(
            StopReason.MQC_REPAIR_EXHAUSTED_P5,
            f"curator_coherence(validate) did not reach valid+closeoutReady: {json.dumps(validate)[:500]}",
        )


def _prepared_candidates(prep: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    if not prep.get("ok") or prep.get("state") != "prepared":
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"curator_coherence(prepare) refused: {json.dumps(prep)[:500]}",
        )
    binding = str(prep.get("preparedBindingDigest") or "")
    path = str(prep.get("candidatesPath") or "")
    if not binding or not path or not Path(path).is_file():
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"curator_coherence(prepare) returned no binding digest or candidate file: {prep}",
        )
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    return list(document.get("candidates") or ()), binding


def _judge_candidates(
    run: PhaseRun,
    phase1: Phase1Result,
    phase2: Phase2Result,
    candidates: list[dict[str, Any]],
    result: Phase5Result,
) -> list[dict[str, Any]]:
    if not candidates:
        return []
    changed_memory = _changed_memory_files(run.cfg.memory_root)
    summaries = {
        "edited_cards": phase1.edited_cards,
        "card_judgments": phase1.card_judgments,
        "invariant_dispositions": {
            key: value.get("disposition") for key, value in phase2.invariant_outcomes.items()
        },
    }
    batches = [
        candidates[index : index + run.cfg.max_coherence_batch_size]
        for index in range(0, len(candidates), run.cfg.max_coherence_batch_size)
    ]
    judgments: list[dict[str, Any]] = []
    for batch_index, batch in enumerate(batches, start=1):
        judgments.extend(
            _judge_one_batch(run, (batch_index, len(batches), batch), changed_memory, summaries)
        )
    verify_coverage(candidates, judgments)
    result.judgment_count = len(judgments)
    return judgments


def _judge_one_batch(
    run: PhaseRun,
    batch_meta: tuple[int, int, list[dict[str, Any]]],
    changed_memory: list[str],
    summaries: dict[str, Any],
) -> list[dict[str, Any]]:
    batch_index, total_batches, batch = batch_meta
    call = run.llm.call_json(
        ModelCallSpec(
            phase="phase5_coherence",
            slice_label=f"batch{batch_index}_of_{total_batches}",
            system_prompt=run.p0.static_system_prompt,
            user_prompt=build_phase5_coherence_prompt(
                batch_index=batch_index,
                total_batches=total_batches,
                candidates=batch,
                changed_memory_files=changed_memory,
                phase_summaries=summaries,
            ),
        )
    )
    raw = [row for row in call.parsed_json.get("judgments") or () if isinstance(row, dict)]
    valid, missing, extra, duplicate = partition_judgments(batch, raw)
    if missing or extra or duplicate:
        _repair_batch_coverage(
            run,
            (batch_index, total_batches),
            (missing, extra, duplicate),
            (changed_memory, summaries),
            valid,
        )
    ordered = [
        valid[_tuple_key(candidate)] for candidate in batch if _tuple_key(candidate) in valid
    ]
    verify_coverage(batch, ordered)
    return ordered


def _repair_batch_coverage(
    run: PhaseRun,
    batch_bounds: tuple[int, int],
    deficits: tuple[list[dict[str, Any]], list[TupleKey], list[TupleKey]],
    context: tuple[list[str], dict[str, Any]],
    valid: dict[TupleKey, dict[str, Any]],
) -> None:
    batch_index, total_batches = batch_bounds
    missing, extra, duplicate = deficits
    changed_memory, summaries = context
    prompt = build_phase5_coherence_repair_prompt(
        Phase5CoherenceRepairRequest(
            batch_index=batch_index,
            total_batches=total_batches,
            missing_candidates=missing,
            malformed_tuples=[_tuple_document(key) for key in extra],
            duplicate_tuples=[_tuple_document(key) for key in duplicate],
            changed_memory_files=changed_memory,
            phase_summaries=summaries,
        )
    )
    retry = run.llm.call_json(
        ModelCallSpec(
            phase="phase5_coherence_repair",
            slice_label=f"batch{batch_index}_retry",
            system_prompt=run.p0.static_system_prompt,
            user_prompt=prompt,
        )
    )
    retry_raw = [row for row in retry.parsed_json.get("judgments") or () if isinstance(row, dict)]
    retry_valid, retry_missing, retry_extra, retry_duplicate = partition_judgments(
        missing, retry_raw
    )
    valid.update(retry_valid)
    if retry_missing or retry_extra or retry_duplicate:
        raise HarnessAbort(
            StopReason.MQC_REPAIR_EXHAUSTED_P5,
            "coherence judgments did not cover every prepared candidate after repair: "
            f"missing={[_tuple_key(row) for row in retry_missing]}",
        )


def _publish(
    run: PhaseRun,
    judgments: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    binding_digest: str,
) -> dict[str, Any]:
    request = {
        "action": "publish",
        "contract_path": str(run.cfg.contract_path),
        "semantic_requirement_revision": f"{run.p0.leaf_id}@v1",
        "delivery_attempt": "curated-attempt-1",
        "expected_prepared_binding_digest": binding_digest,
        "judgments": judgments,
    }
    reply = run.bridge.curator_coherence(request)
    if reply.get("ok"):
        return reply
    repaired = _repair_publish_refusal(run, judgments, candidates, reply)
    retry = run.bridge.curator_coherence(
        {**request, "delivery_attempt": "curated-attempt-2", "judgments": repaired}
    )
    if not retry.get("ok"):
        raise HarnessAbort(
            StopReason.MQC_REPAIR_EXHAUSTED_P5,
            f"curator_coherence(publish) refused: {json.dumps(retry)[:600]}",
        )
    return retry


def _repair_publish_refusal(
    run: PhaseRun,
    judgments: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    reply: dict[str, Any],
) -> list[dict[str, Any]]:
    offending = find_offending_judgments(
        judgments,
        reply,
        code_root=run.cfg.code_root,
        memory_root=run.cfg.memory_root,
        contract=run.bridge.contract,
    )
    if not offending:
        raise HarnessAbort(
            StopReason.MQC_REPAIR_EXHAUSTED_P5,
            f"curator_coherence(publish) refused without a repairable evidence reference: {json.dumps(reply)[:500]}",
        )
    candidate_by_key = {_tuple_key(candidate): candidate for candidate in candidates}
    offending_candidates = [
        candidate_by_key[key]
        for key in {_tuple_key(judgment) for judgment in offending}
        if key in candidate_by_key
    ]
    prompt = build_phase5_coherence_publish_repair_prompt(
        Phase5PublishRepairRequest(
            offending_candidates=offending_candidates,
            offending_judgments=offending,
            refusal_summary=str(reply.get("summary") or ""),
            refusal_detail=str(reply.get("detail") or ""),
            changed_memory_files=_changed_memory_files(run.cfg.memory_root),
            phase_summaries={},
        )
    )
    call = run.llm.call_json(
        ModelCallSpec(
            phase="phase5_coherence_publish_repair",
            slice_label="publish_retry",
            system_prompt=run.p0.static_system_prompt,
            user_prompt=prompt,
        )
    )
    repaired_rows = [
        row for row in call.parsed_json.get("judgments") or () if isinstance(row, dict)
    ]
    verify_coverage(offending_candidates, repaired_rows)
    repaired_by_key = {_tuple_key(row): row for row in repaired_rows}
    return [repaired_by_key.get(_tuple_key(row), row) for row in judgments]


def _tuple_key(row: dict[str, Any]) -> TupleKey:
    return (
        str(row.get("sourceFile") or ""),
        str(row.get("onboardingFile") or ""),
        str(row.get("classification") or ""),
    )


def _tuple_document(key: TupleKey) -> dict[str, str]:
    return {"sourceFile": key[0], "onboardingFile": key[1], "classification": key[2]}


def partition_judgments(
    candidates: list[dict[str, Any]], judgments: list[dict[str, Any]]
) -> tuple[dict[TupleKey, dict[str, Any]], list[dict[str, Any]], list[TupleKey], list[TupleKey]]:
    """Split emitted judgments into covered, missing, extra and duplicate groups."""

    expected = {_tuple_key(candidate) for candidate in candidates}
    valid: dict[TupleKey, dict[str, Any]] = {}
    extra: list[TupleKey] = []
    duplicate: list[TupleKey] = []
    for judgment in judgments:
        key = _tuple_key(judgment)
        if key not in expected:
            extra.append(key)
        elif key in valid:
            duplicate.append(key)
        else:
            valid[key] = judgment
    missing = [candidate for candidate in candidates if _tuple_key(candidate) not in valid]
    return valid, missing, extra, duplicate


def verify_coverage(candidates: list[dict[str, Any]], judgments: list[dict[str, Any]]) -> None:
    """Every candidate must carry exactly one judgment."""

    expected = {_tuple_key(candidate) for candidate in candidates}
    seen: set[TupleKey] = set()
    duplicates: list[TupleKey] = []
    for judgment in judgments:
        key = _tuple_key(judgment)
        if key in seen:
            duplicates.append(key)
        seen.add(key)
    if seen != expected or duplicates:
        raise HarnessAbort(
            StopReason.MQC_REPAIR_EXHAUSTED_P5,
            "coherence judgment coverage is not exactly one per candidate: "
            f"missing={sorted(expected - seen)} extra={sorted(seen - expected)} duplicates={duplicates}",
        )


def find_offending_judgments(
    judgments: list[dict[str, Any]],
    reply: dict[str, Any],
    *,
    code_root: Path,
    memory_root: Path,
    contract: Any | None = None,
) -> list[dict[str, Any]]:
    """The judgments whose ``evidenceRef`` names no existing regular file."""

    text = json.dumps(reply, ensure_ascii=False)
    offending: list[dict[str, Any]] = []
    for judgment in judgments:
        reference = str(judgment.get("evidenceRef") or "")
        if not _evidence_exists(
            reference, code_root=code_root, memory_root=memory_root, contract=contract
        ) or (reference and reference in text):
            offending.append(judgment)
    return offending


def _evidence_exists(
    reference: str, *, code_root: Path, memory_root: Path, contract: Any | None = None
) -> bool:
    if contract is not None:
        try:
            resolve_curator_evidence_ref(contract, reference)
        except CuratorCoherenceError:
            return False
        return True
    if ":" not in reference:
        return False
    prefix, path = reference.split(":", 1)
    if prefix == "code":
        return (code_root / path).is_file()
    if prefix == "memory":
        relative = path.removeprefix("onboarding/")
        return (memory_root / relative).is_file() or (
            memory_root / "onboarding" / relative
        ).is_file()
    return False


def _changed_memory_files(memory_root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(memory_root), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    files: list[str] = []
    for line in result.stdout.splitlines():
        path = line[3:].strip()
        if path:
            files.append(path)
    return sorted(set(files))


__all__ = [
    "Phase5Result",
    "find_offending_judgments",
    "partition_judgments",
    "run_phase5",
    "verify_coverage",
]
