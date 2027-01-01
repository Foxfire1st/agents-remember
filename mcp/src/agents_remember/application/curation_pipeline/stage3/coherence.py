"""Stage 3 coherence preparation, ground-truth checks, evidence digests, and publish (0 regexes)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents_remember.application.curation_pipeline.backends.token_gate import count_tokens
from agents_remember.errors import CuratorCoherenceError
from agents_remember.models.lifecycles.curator_coherence import CuratorCoherenceJudgment
from agents_remember.worktrees.integration.closeout.curator_coherence_paths import (
    resolve_curator_evidence_ref,
)

from .. import config as _cfg
from .. import draft as _d
from ..batching import OUTPUT_TOKENS_COHERENCE, BatchRunTelemetry, run_halving_batches
from ..prompts import (
    CURATOR_DISPOSITIONS,
    build_stage3_coherence_prompt,
    compact_json,
    sanitize_prompt_value,
)
from ..stage2.closure import resolve_one_based_index
from ..stage2.dtos import EvidenceRef
from . import coherence_truth as _ct
from . import rejudge_context as _rctx
from .rejudge import PackedBatchSpec, Stage3Inputs, _extract_reply_problems, run_packed_batches

TupleKey = tuple[str, str, str]
_VALID_DISP = frozenset(CURATOR_DISPOSITIONS)
_SR = _cfg.StopReason
_JF1 = ("sourceFile", "onboardingFile", "classification")
_JUDG_FLDS = (*_JF1, "disposition", "rationale", "evidenceRef")


@dataclass(frozen=True, slots=True)
class _CoherenceEnv:
    changed_mem: list[str]
    summaries: _d.Row
    attempt_round: int = 1
    judged_evidence_digests: dict[str, str] = field(default_factory=dict)
    truth_by_pair: dict[tuple[str, str], _ct.CoherenceCandidateTruth] = field(default_factory=dict)
    last_errors: list[_d.Row] = field(default_factory=list)
    seen_prompt_shas: set[str] = field(default_factory=set)


def _tuple_key(row: Mapping[str, Any]) -> TupleKey:
    s = _d.sval
    return (s(row, "sourceFile"), s(row, "onboardingFile"), s(row, "classification"))


def _changed_memory_files(memory_root: Path) -> list[str]:
    if not memory_root.is_dir() or not (memory_root / ".git").exists():
        return []
    proc = _d.git_run(memory_root, "status", "--porcelain", "-z")
    if proc.returncode != 0:
        _cfg.abort(
            _SR.SCHEMA_OR_REGISTRY_DRIFT,
            f"git status failed: {proc.stderr.decode(errors='replace').strip()}",
        )
    toks, out, i = proc.stdout.decode("utf-8", errors="replace").split("\0"), [], 0
    while i < len(toks):
        if len(ent := toks[i]) >= 4:
            if rel := ent[3:]:
                out.append(rel)
            if "R" in ent[:2] or "C" in ent[:2]:
                i += 1
        i += 1
    return sorted(set(out))


def _prompt(
    ctx: Stage3Inputs, coh: _CoherenceEnv, cands: list[_d.Row], ref: _d.Row | None = None
) -> str:
    cm = getattr(coh, "changed_mem", ())
    sm = getattr(coh, "summaries", {})
    sr = getattr(ctx, "strip_roots", ())
    return build_stage3_coherence_prompt(
        cands, changed_memory_files=cm, summaries=sm, refusal=ref, strip_roots=sr
    )


def _run_coherence(ctx: Stage3Inputs, *, attempt_round: int = 1) -> None:
    cp = str(ctx.cfg.contract_path)
    prep = ctx.bridge.curator_coherence({"action": "prepare", "contract_path": cp})
    ctx.result.coherence_prepare = prep
    bind, path = _d.sval(prep, "preparedBindingDigest"), _d.sval(prep, "candidatesPath")
    bad = not prep.get("ok") or prep.get("state") != "prepared" or not bind
    if bad or not path or not Path(path).is_file():
        _cfg.abort(_SR.SCHEMA_OR_REGISTRY_DRIFT, f"curator_coherence(prepare) invalid: {prep}")
    cands = list(json.loads(Path(path).read_text(encoding="utf-8")).get("candidates") or ())
    ctx.result.coherence_candidates = len(cands)
    c = getattr(ctx.bridge, "contract", None)
    mbase = str(getattr(c, "memory_base_commit", "") or "")
    tctx = _ct.CoherenceTruthContext(
        ctx.stage0.base_commit, mbase, c, ctx.stage0.task_doc_rel_str, ctx.stage0.file_diffs
    )
    truth = _ct.collect_coherence_truth(ctx.cfg.code_root, ctx.cfg.memory_root, cands, tctx)
    disps = {k: v.get("disposition") for k, v in ctx.stage2.invariant_outcomes.items()}
    sums = {"edited_cards": ctx.stage1.edited_cards, "invariant_dispositions": disps}
    coh = _CoherenceEnv(_changed_memory_files(ctx.cfg.memory_root), sums, attempt_round, {}, truth)
    judgs = _judge_coherence_batches(ctx, cands, coh)
    ctx.result.coherence_judgments = len(judgs)
    ctx.result.coherence_publish = _publish_coherence(ctx, coh, cands, judgs, bind)
    val = ctx.bridge.curator_coherence({"action": "validate", "contract_path": cp})
    ctx.result.coherence_validate = val
    passed = bool(
        val.get("ok") and val.get("state") == "valid" and val.get("closeoutReady") is True
    )
    sink = getattr(ctx.cfg, "event_sink", None)
    ev = {"gate": "curator_coherence", "ok": passed, "candidates": len(cands)}
    _cfg.emit_pipeline_event(sink, "gate_checked", **ev, judgments=len(judgs))
    if not passed:
        _cfg.abort(
            _SR.GATE_FAILED,
            f"stage3_coherence: curator_coherence(validate) failed: {json.dumps(val)[:500]}",
        )


def _enrich(
    cands: list[_d.Row], truth: Mapping[tuple[str, str], _ct.CoherenceCandidateTruth]
) -> list[_d.Row]:
    out: list[_d.Row] = []
    for c in cands:
        key = (_d.sval(c, "sourceFile").lstrip("/"), _d.sval(c, "onboardingFile").lstrip("/"))
        t = truth.get(key)
        out.append({**c, "ground_truth": t.to_prompt_facts()} if t else dict(c))
    return out


def _judge_coherence_batches(
    ctx: Stage3Inputs, cands: list[_d.Row], coh: _CoherenceEnv
) -> list[_d.Row]:
    if not cands:
        return []
    valid, c = dict[TupleKey, _d.Row](), getattr(ctx.bridge, "contract", None)
    truth = getattr(coh, "truth_by_pair", {})
    sr = getattr(ctx, "strip_roots", ())

    def _render_cand(cand: _d.Row) -> str:
        return compact_json(sanitize_prompt_value(_enrich([cand], truth)[0], strip_roots=sr))

    def _render_batch(sub: list[_d.Row]) -> str:
        return _prompt(ctx, coh, _enrich(sub, truth))

    spec = PackedBatchSpec(
        _prompt(ctx, coh, []),
        OUTPUT_TOKENS_COHERENCE,
        "stage3_coherence",
        "batch",
        render_item=_render_cand,
        render_batch=_render_batch,
    )

    def _one(sub: list[_d.Row], lbl: str) -> None:
        _judge_one_coherence_batch(ctx, coh, lbl, sub, valid)

    run_packed_batches(
        ctx.client,
        cands,
        spec,
        _one,
        after_batch=lambda: _verify_digests(c, coh.judged_evidence_digests),
    )
    ordered = [valid[_tuple_key(x)] for x in cands if _tuple_key(x) in valid]
    if len(ordered) != len(cands):
        miss = [_tuple_key(x) for x in cands if _tuple_key(x) not in valid][:4]
        errs = getattr(coh, "last_errors", ())[-3:]
        tail = f" missing={miss} last_errors={errs}" if (miss or errs) else ""
        _cfg.abort(
            _SR.LLM_SCHEMA_INVALID,
            f"stage3_coherence: covered {len(ordered)}/{len(cands)} candidates{tail}",
        )
    return ordered


def _verify_digests(contract: Any, digests: Mapping[str, str]) -> None:
    if contract is None or not digests:
        return
    for ref, sha in digests.items():
        try:
            cur = hashlib.sha256(
                resolve_curator_evidence_ref(contract, ref).read_bytes()
            ).hexdigest()
        except (CuratorCoherenceError, OSError) as exc:
            _cfg.abort(_SR.CHECKPOINT_DRIFT, f"cited evidence drifted ({ref}): {exc}")
        if cur != sha:
            _cfg.abort(_SR.CHECKPOINT_DRIFT, f"cited coherence evidence drifted: {ref}")


def _evidence_ref_hint(
    contract: Any, ref: str, exc: Exception, truth: _ct.CoherenceCandidateTruth | None
) -> str:
    if truth is not None and truth.fallback_evidence_ref:
        return f"{exc} (source and card deleted; use {truth.fallback_evidence_ref})"
    if (
        truth is not None
        and truth.card_md_exists
        and (ref.startswith("code:") or not truth.source_exists)
    ):
        return f"{exc} (use memory:{truth.card_rel})"
    if truth is not None and truth.source_exists and not truth.card_md_exists:
        return f"{exc} (onboarding card absent; use code:{truth.source_file})"
    if ref.startswith("memory:") and not ref.startswith("memory:onboarding/"):
        cand = f"memory:onboarding/{ref[7:].lstrip('/')}"
        try:
            resolve_curator_evidence_ref(contract, cand)
            return f"{exc} (did you mean {cand}?)"
        except CuratorCoherenceError:
            pass
    if truth is not None and truth.card_md_exists:
        return f"{exc} (use memory:{truth.card_rel})"
    return str(exc)


def _validate_coherence_evidence_ref(
    contract: Any,
    ref: str,
    *,
    judged_evidence_digests: dict[str, str] | None = None,
    truth: _ct.CoherenceCandidateTruth | None = None,
) -> str | None:
    if contract is None:
        return None
    try:
        parsed = EvidenceRef.parse(ref)
        ev_p = resolve_curator_evidence_ref(contract, parsed.render())
    except (ValueError, CuratorCoherenceError) as exc:
        return _evidence_ref_hint(contract, ref, exc, truth)
    if judged_evidence_digests is not None:
        try:
            sha = hashlib.sha256(ev_p.read_bytes()).hexdigest()
        except OSError as exc:
            _cfg.abort(_SR.CHECKPOINT_DRIFT, f"evidence unreadable ({ref}): {exc}")
        if (prior := judged_evidence_digests.get(ref)) is not None and prior != sha:
            _cfg.abort(_SR.CHECKPOINT_DRIFT, f"cited coherence evidence drifted: {ref}")
        judged_evidence_digests[ref] = sha
    return None


def _retry_missing(
    ctx: Stage3Inputs,
    coh: _CoherenceEnv,
    state: tuple[set[TupleKey], dict[TupleKey, _d.Row], list[_d.Row]],
    missing: list[_d.Row],
    label: str,
) -> None:
    _, valid, ref_errors = state
    if not (pend := [c for c in missing if _tuple_key(c) not in valid]):
        return
    pend_keys = {_tuple_key(c) for c in pend}
    enriched = _enrich(pend, getattr(coh, "truth_by_pair", {}))
    budget = int(getattr(ctx.client, "prompt_budget", 0) or 0)
    sys_tok = count_tokens(str(getattr(ctx.client, "system_prompt", "") or ""))
    pr = _rctx.fit_feedback_list_to_budget(
        lambda fb: _prompt(
            ctx,
            coh,
            enriched,
            {"missing": len(pend), **({"validation_errors": fb} if fb else {})},
        ),
        ref_errors,
        sys_tok=sys_tok,
        budget=budget,
        label="stage3_coherence_repair",
    )
    pr_sha = hashlib.sha256(pr.encode("utf-8")).hexdigest()
    seen_shas = getattr(coh, "seen_prompt_shas", None)
    if isinstance(seen_shas, set):
        if pr_sha in seen_shas:
            return
        seen_shas.add(pr_sha)
    contract = getattr(ctx.bridge, "contract", None)
    retry = ctx.client.call_json(
        phase="stage3_coherence_repair",
        slice_label=label,
        user_prompt=pr,
        use_shared_prefix=False,
    )
    new_errs = _absorb_judgments(retry.parsed_json, pend_keys, valid, coh, contract=contract)
    if new_errs:
        ref_errors.extend(new_errs)
    elif [c for c in missing if _tuple_key(c) not in valid]:
        ref_errors.append(
            {
                "error": f"omitted {len(pend)} pending candidate(s); return every candidate in judgments[]"
            }
        )


def _judge_one_coherence_batch(
    ctx: Stage3Inputs,
    coh: _CoherenceEnv,
    label: str,
    batch: list[_d.Row],
    valid: dict[TupleKey, _d.Row],
) -> None:
    if not (pend := [c for c in batch if _tuple_key(c) not in valid]):
        return
    exp, c = {_tuple_key(x) for x in pend}, getattr(ctx.bridge, "contract", None)
    pr = _prompt(ctx, coh, _enrich(pend, getattr(coh, "truth_by_pair", {})))
    if isinstance(seen_shas := getattr(coh, "seen_prompt_shas", None), set):
        seen_shas.add(hashlib.sha256(pr.encode("utf-8")).hexdigest())
    call = ctx.client.call_json(
        phase="stage3_coherence", slice_label=label, user_prompt=pr, use_shared_prefix=False
    )
    ref_errs = _absorb_judgments(call.parsed_json, exp, valid, coh, contract=c)
    if miss := [x for x in pend if _tuple_key(x) not in valid]:
        tel = getattr(ctx.client, "telemetry", None) or BatchRunTelemetry()
        st = (exp, valid, ref_errs)
        run_halving_batches(
            miss,
            lambda sub, lbl: _retry_missing(ctx, coh, st, sub, lbl),
            telemetry=tel,
            label_prefix=f"{label}_missing",
        )
        if ref_errs and isinstance(le := getattr(coh, "last_errors", None), list):
            le.extend(ref_errs[-4:])
    _verify_digests(c, coh.judged_evidence_digests)


def _absorb_judgments(
    parsed: Mapping[str, Any],
    expected: set[TupleKey],
    valid: dict[TupleKey, _d.Row],
    coh: _CoherenceEnv,
    *,
    contract: Any = None,
) -> list[_d.Row]:
    errs: list[_d.Row] = []
    for row in _d.as_maps(parsed.get("judgments")):
        key = _tuple_key(row)
        if key in valid:
            continue
        if key not in expected:
            errs.append(
                {
                    "sourceFile": key[0],
                    "onboardingFile": key[1],
                    "classification": key[2],
                    "error": "copy candidate sourceFile, onboardingFile (no extra 'onboarding/' prefix), and classification verbatim",
                }
            )
            continue
        if (disp := _d.sval(row, "disposition")) not in _VALID_DISP:
            errs.append(
                {
                    "sourceFile": key[0],
                    "onboardingFile": key[1],
                    "error": f"invalid disposition {disp!r}; expected one of {sorted(_VALID_DISP)}",
                }
            )
            continue
        try:
            cl = CuratorCoherenceJudgment.model_validate(
                {k: row.get(k) for k in _JUDG_FLDS}
            ).model_dump()
        except Exception as exc:
            errs.append({"sourceFile": key[0], "onboardingFile": key[1], "error": str(exc)[:240]})
            continue
        truth = getattr(coh, "truth_by_pair", {}).get((key[0].lstrip("/"), key[1].lstrip("/")))
        src, onb = cl["sourceFile"], cl["onboardingFile"]
        digs, ev_ref = coh.judged_evidence_digests, str(cl["evidenceRef"])
        if err := _validate_coherence_evidence_ref(
            contract, ev_ref, judged_evidence_digests=digs, truth=truth
        ):
            errs.append(
                {"sourceFile": src, "onboardingFile": onb, "evidenceRef": ev_ref, "error": err}
            )
            continue
        valid[key] = cl
    return errs


def _judgment_index_from_problem(p: Mapping[str, Any], length: int) -> int | None:
    if _d.sval(p, "where_section") == "judgments" and (idx := p.get("where_index")) is not None:
        return resolve_one_based_index(idx, length)
    w = _d.sval(p, "where")
    if w.startswith("judgments["):
        inn, sep, _ = w[10:].partition("]")
        if sep == "]" and inn.isascii() and inn.isdigit() and len(inn) <= 10:
            return resolve_one_based_index(int(inn), length)
    return None


def _offending_candidates(
    cands: list[_d.Row], probs: list[Any], *, judgs: Sequence[_d.Row] | None = None
) -> list[_d.Row]:
    targets = {
        tv
        for p in _d.as_maps(probs)
        for k in ("target_id", "sourceFile", "onboardingFile")
        if (tv := _d.sval(p, k))
    }
    ref_list = list(judgs) if judgs is not None else cands
    idx_keys: set[tuple[str, str, str]] = set()
    for p in _d.as_maps(probs):
        if (idx := _judgment_index_from_problem(p, len(ref_list))) is not None:
            idx_keys.add(_tuple_key(ref_list[idx]))
    off = [
        c
        for c in cands
        if _tuple_key(c) in idx_keys
        or _d.sval(c, "sourceFile") in targets
        or _d.sval(c, "onboardingFile") in targets
        or f"{_d.sval(c, 'sourceFile')}::{_d.sval(c, 'onboardingFile')}" in targets
    ]
    return off or list(cands)


def _publish_coherence(
    ctx: Stage3Inputs, coh: _CoherenceEnv, cands: list[_d.Row], judgs: list[_d.Row], binding: str
) -> _d.Row:
    rn = coh.attempt_round
    pfx = f"curated-attempt-r{rn}" if rn > 1 else "curated-attempt-1"
    sem_rev = f"{ctx.stage0.leaf_id or 'leaf'}@v1"
    req: _d.Row = {
        "action": "publish",
        "contract_path": str(ctx.cfg.contract_path),
        "delivery_attempt": pfx,
        "semantic_requirement_revision": sem_rev,
        "expected_prepared_binding_digest": binding,
        "judgments": judgs,
        "expected_evidence_digests": dict(coh.judged_evidence_digests),
    }
    rep = ctx.bridge.curator_coherence(req)
    if rep.get("ok"):
        return rep
    if rep.get("state") == "drift":
        _cfg.abort(_SR.CHECKPOINT_DRIFT, f"coherence publish drift: {rep}")
    probs = _extract_reply_problems(rep)
    off = _offending_candidates(cands, probs, judgs=judgs)
    off_keys = {_tuple_key(c) for c in off}
    valid = {k: j for j in judgs if (k := _tuple_key(j)) not in off_keys}
    tel = getattr(ctx.client, "telemetry", None) or BatchRunTelemetry()
    st = (off_keys, valid, [{"publish_problems": probs}])
    run_halving_batches(
        off,
        lambda sub, lbl: _retry_missing(ctx, coh, st, sub, lbl),
        telemetry=tel,
        label_prefix="publish_repair",
    )
    if missing := sorted(off_keys - set(valid)):
        _cfg.abort(
            _SR.LLM_SCHEMA_INVALID,
            f"stage3_coherence: coherence repair omitted judgments: {missing}",
        )
    repaired = [valid[_tuple_key(c)] for c in cands if _tuple_key(c) in valid]
    active_refs = {str(j.get("evidenceRef") or "") for j in repaired if j.get("evidenceRef")}
    digs = {k: v for k, v in coh.judged_evidence_digests.items() if k in active_refs}
    coh.judged_evidence_digests.clear()
    coh.judged_evidence_digests.update(digs)
    rid = f"curated-attempt-r{rn}-retry" if rn > 1 else "curated-attempt-2"
    req2 = {
        **req,
        "delivery_attempt": rid,
        "judgments": repaired,
        "expected_evidence_digests": digs,
    }
    rep2 = ctx.bridge.curator_coherence(req2)
    if rep2.get("state") == "drift":
        _cfg.abort(_SR.CHECKPOINT_DRIFT, f"coherence publish drift: {rep2}")
    if not rep2.get("ok"):
        _cfg.abort(
            _SR.GATE_FAILED,
            f"stage3_coherence: curator_coherence(publish) failed: {rep2}",
        )
    return rep2
