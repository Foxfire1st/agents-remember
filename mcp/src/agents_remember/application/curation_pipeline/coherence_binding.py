"""Scratch and live curator-coherence semantic prepare binding and drift verification (0 regexes)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agents_remember.application.memory_quality import census
from agents_remember.errors import CuratorCoherenceError, TaskIntentError
from agents_remember.models.lifecycles.curator_coherence import CuratorCoherenceJudgment
from agents_remember.tasks.document_refs import TaskDocumentRefError
from agents_remember.tasks.task_intent import task_intent_identity
from agents_remember.worktrees.integration.closeout import curator_coherence as _cc
from agents_remember.worktrees.integration.closeout import curator_coherence_paths
from agents_remember.worktrees.queue.closeout_projection_members import (
    candidate_task_topology_fingerprint,
)
from agents_remember.worktrees.worktree_contract import WorktreeContract

from .worktree_tx import ScratchCoherenceBinding, capture_memory_tree


def canonical_candidates_digest(candidates: Sequence[Mapping[str, Any]]) -> str:
    """Compute canonical SHA-256 digest of a coherence candidate list."""
    raw = json.dumps(list(candidates), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def observe_semantic_prepare_bindings(
    live_contract: WorktreeContract,
) -> tuple[str | None, str | None, str | None]:
    """Observe ``(task_intent_digest, task_topology_fingerprint, predecessor_digest)``."""
    try:
        predecessor: str | None = _cc.current_curator_coherence_predecessor(live_contract)
    except CuratorCoherenceError:
        predecessor = None
    try:
        candidate, master, sprint, graph = _cc._task_context(live_contract)
        topology_fp = candidate_task_topology_fingerprint(sprint, master, candidate, graph=graph)
        intent_digest = task_intent_identity(live_contract.task_root, candidate).digest
    except (CuratorCoherenceError, TaskDocumentRefError, TaskIntentError):
        return None, None, predecessor
    return intent_digest, topology_fp, predecessor


def prepare_scratch_coherence(
    live_contract: WorktreeContract, scratch_contract: WorktreeContract, scratch_mem: Path
) -> tuple[dict[str, Any], list[dict[str, Any]], ScratchCoherenceBinding]:
    """Compute coherence candidates for ``scratch_mem`` and bind trees plus semantic identities."""
    from .scratch_routes import build_scratch_census  # noqa: PLC0415

    prepared = build_scratch_census(live_contract, scratch_mem)
    candidates = [c.model_dump(mode="json") for c in census.census_curator_candidates(prepared)]
    reports = scratch_contract.worktree_group / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    cand_path = reports / "curator-coherence-candidates.json"
    raw = (
        json.dumps({"candidates": candidates}, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    )
    cand_path.write_text(raw, encoding="utf-8")
    code_tree = capture_memory_tree(scratch_contract.code_worktree)
    mem_tree = capture_memory_tree(scratch_mem)
    intent_dig, topo_fp, pred_dig = observe_semantic_prepare_bindings(live_contract)
    digest_input = (
        f"{code_tree}:{mem_tree}:{intent_dig or ''}:{topo_fp or ''}:{pred_dig or ''}:{raw}"
    )
    digest = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()
    binding = ScratchCoherenceBinding(
        prepared_binding_digest=digest,
        code_tree=code_tree,
        scratch_memory_tree=mem_tree,
        candidates_digest=canonical_candidates_digest(candidates),
        task_intent_digest=intent_dig,
        task_topology_fingerprint=topo_fp,
        predecessor_authority_digest=pred_dig,
    )
    payload = {
        "ok": True,
        "state": "prepared",
        "preparedBindingDigest": digest,
        "candidatesPath": cand_path.as_posix(),
        "candidateCount": len(candidates),
    }
    return payload, candidates, binding


def _check_binding_identity(
    binding: ScratchCoherenceBinding | None, req: Mapping[str, Any]
) -> list[dict[str, str]]:
    if binding is None:
        return [{"where": "expected_prepared_binding_digest", "message": "coherence not prepared"}]
    supplied = str(req.get("expected_prepared_binding_digest") or "").strip()
    if supplied != binding.prepared_binding_digest:
        return [{"where": "expected_prepared_binding_digest", "message": "binding digest mismatch"}]
    return []


def _check_binding_tree_drift(
    contract: WorktreeContract, binding: ScratchCoherenceBinding
) -> list[dict[str, str]]:
    problems: list[dict[str, str]] = []
    if capture_memory_tree(contract.code_worktree) != binding.code_tree:
        problems.append({"where": "binding", "message": "code tree drifted since prepare"})
    mem = contract.memory_worktree
    if mem is None or capture_memory_tree(mem) != binding.scratch_memory_tree:
        problems.append({"where": "binding", "message": "scratch memory drifted since prepare"})
    return problems


def check_expected_evidence_digests(
    contract: WorktreeContract,
    expected_ev: Any,
    ev_hashes: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    """Verify judgment-time evidence digests against current disk bytes."""
    if not isinstance(expected_ev, Mapping):
        return []
    problems: list[dict[str, str]] = []
    checked: set[str] = set()
    if ev_hashes is not None:
        for ref, current_sha in ev_hashes.items():
            if ref in expected_ev and str(expected_ev[ref]) != current_sha:
                problems.append(
                    {
                        "where": "evidence_digests",
                        "message": f"cited evidence drifted since judgment: {ref}",
                    }
                )
            checked.add(ref)
    for raw_ref, expected_sha in expected_ev.items():
        ref = str(raw_ref)
        if ref in checked:
            continue
        try:
            ev_path = curator_coherence_paths.resolve_curator_evidence_ref(contract, ref)
            current_sha = hashlib.sha256(ev_path.read_bytes()).hexdigest()
        except (CuratorCoherenceError, OSError) as err:
            problems.append(
                {
                    "where": "evidence_digests",
                    "message": f"cited evidence drifted since judgment: {ref} ({err})",
                }
            )
            continue
        if current_sha != str(expected_sha):
            problems.append(
                {
                    "where": "evidence_digests",
                    "message": f"cited evidence drifted since judgment: {ref}",
                }
            )
    return problems


def _validate_one_judgment(
    contract: WorktreeContract, idx: int, row: Any
) -> tuple[dict[str, Any] | None, tuple[str, str] | None, dict[str, str] | None]:
    try:
        parsed = CuratorCoherenceJudgment.model_validate(row)
        ev_path = curator_coherence_paths.resolve_curator_evidence_ref(contract, parsed.evidenceRef)
        return (
            parsed.model_dump(),
            (parsed.evidenceRef, hashlib.sha256(ev_path.read_bytes()).hexdigest()),
            None,
        )
    except ValidationError as err:
        return None, None, {"where": f"judgments[{idx}]", "message": str(err)}
    except (CuratorCoherenceError, OSError) as err:
        return None, None, {"where": f"judgments[{idx}].evidenceRef", "message": str(err)}


def stage_scratch_coherence_publish(
    scratch_contract: WorktreeContract,
    expected_candidates: list[dict[str, Any]] | None,
    expected_binding: ScratchCoherenceBinding | None,
    request: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None, ScratchCoherenceBinding | None]:
    """Validate binding, judgments, and cited evidence bytes before staging publication."""
    problems = _check_binding_identity(expected_binding, request)
    if problems or expected_binding is None:
        return {"ok": False, "state": "refused", "problems": problems}, None, None
    expected_ev = request.get("expected_evidence_digests")
    drift_problems = [
        *_check_binding_tree_drift(scratch_contract, expected_binding),
        *check_expected_evidence_digests(scratch_contract, expected_ev),
    ]
    if drift_problems:
        return {"ok": False, "state": "drift", "problems": drift_problems}, None, None
    rows, seen, ev_hashes = [], set(), {}
    for idx, row in enumerate(request.get("judgments") or (), 1):
        doc, ev_pair, err = _validate_one_judgment(scratch_contract, idx, row)
        if err is not None or doc is None or ev_pair is None:
            problems.append(err or {"where": f"judgments[{idx}]", "message": "invalid judgment"})
            continue
        key = (doc["sourceFile"], doc["onboardingFile"], doc["classification"])
        if key in seen:
            problems.append({"where": f"judgments[{idx}]", "message": f"duplicate judgment: {key}"})
            continue
        seen.add(key)
        ev_hashes[ev_pair[0]] = ev_pair[1]
        rows.append(doc)
    if post_drift := check_expected_evidence_digests(scratch_contract, expected_ev, ev_hashes):
        return {"ok": False, "state": "drift", "problems": post_drift}, None, None
    expected = {
        (str(c["sourceFile"]), str(c["onboardingFile"]), str(c["classification"]))
        for c in (expected_candidates or ())
    }
    for label, diff in (("missing", expected - seen), ("unexpected", seen - expected)):
        if diff:
            problems.append({"where": "judgments", "message": f"{label}: {sorted(diff)[:5]}"})
    if problems:
        return {"ok": False, "state": "refused", "problems": problems}, None, None
    staged = {
        "semantic_requirement_revision": str(request.get("semantic_requirement_revision") or ""),
        "delivery_attempt": str(request.get("delivery_attempt") or "curated-attempt-1"),
        "judgments": rows,
    }
    bound = replace(expected_binding, evidence_digests=tuple(sorted(ev_hashes.items())))
    return {"ok": True, "state": "staged", "judgmentCount": len(rows)}, staged, bound


def _resolve_evidence_for_check(
    contract: WorktreeContract | None, code_root: Path | None, ref: str
) -> Path | None:
    if contract is not None:
        return curator_coherence_paths.resolve_curator_evidence_ref(contract, ref)
    ns, sep, rel = ref.partition(":")
    if not sep or ns != "code" or code_root is None or not rel:
        return None
    root = code_root.resolve()
    resolved = (root / rel).resolve(strict=False)
    if resolved.is_relative_to(root) and resolved.is_file():
        return resolved
    raise CuratorCoherenceError("curator-coherence-evidence-invalid", f"missing {ref}")


def _check_semantic_binding_drift(
    contract: WorktreeContract, binding: ScratchCoherenceBinding
) -> list[str]:
    has_any = any(
        val is not None
        for val in (
            binding.task_intent_digest,
            binding.task_topology_fingerprint,
            binding.predecessor_authority_digest,
        )
    )
    if not has_any:
        return []
    cur_intent, cur_topo, cur_pred = observe_semantic_prepare_bindings(contract)
    drift: list[str] = []
    if binding.task_intent_digest is not None and cur_intent != binding.task_intent_digest:
        drift.append("task intent changed after coherence judgment")
    if (
        binding.task_topology_fingerprint is not None
        and cur_topo != binding.task_topology_fingerprint
    ):
        drift.append("task topology changed after coherence judgment")
    if (
        binding.predecessor_authority_digest is not None
        and cur_pred != binding.predecessor_authority_digest
    ):
        drift.append("coherence predecessor changed after coherence judgment")
    return drift


def validate_scratch_coherence_binding(
    contract: WorktreeContract | None,
    binding: ScratchCoherenceBinding,
    *,
    code_root: Path | None = None,
    check_memory_tree: str | None = None,
    check_memory_evidence: bool = True,
) -> list[str]:
    """Re-verify judged trees, semantic prepare bindings, and every cited evidence SHA-256."""
    drift: list[str] = []
    eff_code = contract.code_worktree if contract is not None else code_root
    if eff_code is not None and capture_memory_tree(eff_code) != binding.code_tree:
        drift.append("code tree changed after coherence judgment")
    mem_wt = contract.memory_worktree if contract is not None else None
    mem_tree = check_memory_tree or (capture_memory_tree(mem_wt) if mem_wt is not None else None)
    if mem_tree is not None and mem_tree != binding.scratch_memory_tree:
        drift.append("memory tree changed after coherence judgment")
    if contract is not None:
        drift.extend(_check_semantic_binding_drift(contract, binding))
    for ref, expected_sha in binding.evidence_digests:
        if not check_memory_evidence and ref.startswith("memory:"):
            continue
        try:
            resolved = _resolve_evidence_for_check(contract, eff_code, ref)
            if resolved is None:
                drift.append(f"unresolvable evidence ref {ref}")
            elif hashlib.sha256(resolved.read_bytes()).hexdigest() != expected_sha:
                drift.append(f"cited evidence bytes changed: {ref}")
        except (CuratorCoherenceError, OSError) as err:
            drift.append(f"cited evidence invalid ({ref}): {err}")
    return drift


def _check_expected_prepare_bindings(exp: Any, binding: ScratchCoherenceBinding) -> str | None:
    if not isinstance(exp, Mapping):
        return "live coherence prepare artifact lacks semantic expected bindings"
    if (
        binding.task_intent_digest is None
        or binding.task_topology_fingerprint is None
        or binding.predecessor_authority_digest is None
    ):
        return "scratch coherence binding lacks verified semantic prepare identity"
    intent_obj = exp.get("taskIntent")
    live_intent = intent_obj.get("digest") if isinstance(intent_obj, Mapping) else None
    checks: tuple[tuple[str, Any, str], ...] = (
        ("codeCandidateTree", exp.get("codeCandidateTree"), binding.code_tree),
        ("memoryCandidateTree", exp.get("memoryCandidateTree"), binding.scratch_memory_tree),
        (
            "taskTopologyFingerprint",
            exp.get("taskTopologyFingerprint"),
            binding.task_topology_fingerprint,
        ),
        ("taskIntent.digest", live_intent, binding.task_intent_digest),
        (
            "predecessorAuthorityDigest",
            exp.get("predecessorAuthorityDigest"),
            binding.predecessor_authority_digest,
        ),
    )
    for label, observed, expected in checks:
        if not isinstance(observed, str):
            return f"live coherence prepare {label} missing or non-string"
        if observed != expected:
            return f"live coherence prepare {label} drifted from scratch-judged binding"
    return None


def verify_live_coherence_prepare(
    prep: Mapping[str, Any], binding: ScratchCoherenceBinding
) -> str | None:
    """Confirm freshly prepared live coherence candidates AND semantic bindings match scratch."""
    cpath = str(prep.get("candidatesPath") or "").strip()
    if not cpath or not Path(cpath).is_file():
        return "live coherence prepare produced no readable candidates file"
    try:
        loaded = json.loads(Path(cpath).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return f"live coherence candidates unreadable: {exc}"
    if not isinstance(loaded, Mapping) or not isinstance(cands := loaded.get("candidates"), list):
        return "live coherence candidates file lacks a valid object and candidates list"
    if canonical_candidates_digest(cands) != binding.candidates_digest:
        return "live coherence candidates diverged from scratch-judged candidates"
    return _check_expected_prepare_bindings(loaded.get("expected"), binding)


def verify_live_coherence_candidates(
    prep: Mapping[str, Any], binding: ScratchCoherenceBinding
) -> str | None:
    """Alias for :func:`verify_live_coherence_prepare` verifying candidates and semantic bindings."""
    return verify_live_coherence_prepare(prep, binding)


def build_live_coherence_publish_payload(
    staged_request: Mapping[str, Any],
    contract_path: str,
    prep: Mapping[str, Any],
    caller: Mapping[str, Any],
    binding: ScratchCoherenceBinding | None,
) -> dict[str, Any]:
    """Assemble live publish payload pinning both prepared digest and explicit semantic headers."""
    pay: dict[str, Any] = {
        **dict(staged_request),
        "action": "publish",
        "contract_path": contract_path,
        "expected_prepared_binding_digest": str(prep["preparedBindingDigest"]),
        "caller": dict(caller),
    }
    if binding is not None:
        pay["expected_code_candidate_tree"] = binding.code_tree
        pay["expected_memory_candidate_tree"] = binding.scratch_memory_tree
        if binding.predecessor_authority_digest is not None:
            pay["expected_predecessor_digest"] = binding.predecessor_authority_digest
        if binding.task_topology_fingerprint is not None:
            pay["expected_task_topology_fingerprint"] = binding.task_topology_fingerprint
        if binding.task_intent_digest is not None:
            pay["expected_task_intent"] = {
                "schema": "task-intent/v1",
                "digest": binding.task_intent_digest,
            }
    return pay


__all__ = [
    "build_live_coherence_publish_payload",
    "canonical_candidates_digest",
    "check_expected_evidence_digests",
    "observe_semantic_prepare_bindings",
    "prepare_scratch_coherence",
    "stage_scratch_coherence_publish",
    "validate_scratch_coherence_binding",
    "verify_live_coherence_candidates",
    "verify_live_coherence_prepare",
]
