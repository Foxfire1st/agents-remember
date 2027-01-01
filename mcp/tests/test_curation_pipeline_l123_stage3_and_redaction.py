"""Unit tests for Stage 3 coherence indexing, MQC entries/packing/rounds, ROW-* fast-fail, and extraBody redaction."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Self, cast

import httpx
import pytest
from agents_remember.application.curation_pipeline import coherence_binding as cb
from agents_remember.application.curation_pipeline import config as cp_cfg
from agents_remember.application.curation_pipeline import draft as cp_draft
from agents_remember.application.curation_pipeline import lease as cp_lease
from agents_remember.application.curation_pipeline import orchestrator as cp_orch
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.backends.openai_compat import (
    OpenAICompatBackend,
)
from agents_remember.application.curation_pipeline.backends.token_gate import (
    check_request_budget,
    profile_fingerprint_with_digest,
    sanitize_extra_body_for_fingerprint,
    sanitize_profile_fingerprint,
)
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.repair import scoped_repair as sr
from agents_remember.application.curation_pipeline.stage0.prep import Stage0State
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.curation_pipeline.stage3 import coherence as s3_coh
from agents_remember.application.curation_pipeline.stage3 import coherence_truth as s3_ct
from agents_remember.application.curation_pipeline.stage3 import mqc as s3_mqc
from agents_remember.application.curation_pipeline.stage3 import publish as s3_pub
from agents_remember.models.curation_pipeline import (
    LLMCallRequest,
    LLMCallResult,
    OpenAICompatProfileConfig,
    RepairDirective,
)


def _cfg(tmp_path: Path) -> cp_cfg.PipelineConfig:
    code, mem, out = tmp_path / "code", tmp_path / "mem", tmp_path / "out"
    for d in (code, mem, out):
        d.mkdir(parents=True, exist_ok=True)
    contract = tmp_path / "series-contract.md"
    contract.write_text("# contract\n", encoding="utf-8")
    cfg_json = tmp_path / "ar-config.json"
    cfg_json.write_text("{}", encoding="utf-8")
    return cp_cfg.PipelineConfig(
        contract_path=contract,
        code_root=code,
        memory_root=mem,
        out_dir=out,
        config_path=cfg_json,
        ar=cp_cfg.PipelineARSettings(repo_id="agents-remember"),
    )


def _stage0(leaf_id: str = "L123") -> Stage0State:
    return Stage0State(
        leaf_id=leaf_id,
        task_doc_rel_str="tasks/demo/01_leaf.json",
        base_commit="a" * 40,
        bundle={},
        pass1_citation_fix={},
        file_diffs={},
        changed_files=[],
        verified_test_nodeids={},
    )


def _truth(src: str, diff_excerpt: str) -> s3_ct.CoherenceCandidateTruth:
    return s3_ct.CoherenceCandidateTruth(
        source_file=src,
        onboarding_file=f"{src}.md",
        card_rel=f"onboarding/{src}.md",
        sidecar_rel=f"onboarding/{src}.json",
        source_exists=True,
        source_status="modified",
        card_md_exists=True,
        card_md_changed=False,
        sidecar_exists=False,
        sidecar_changed=False,
        prose_changed=False,
        card_deleted=False,
        source_diff_excerpt=diff_excerpt,
    )


class _BudgetBackend:
    """Minimal scripted backend enforcing real ``check_request_budget`` on every call."""

    def __init__(
        self,
        replies: list[dict[str, Any]],
        *,
        budget: int = 8_192,
        max_items: int = 8,
        extra_fp: dict[str, Any] | None = None,
    ) -> None:
        self._replies = list(replies)
        self._budget = budget
        self._max_items = max_items
        self._extra_fp = extra_fp
        self.requests: list[LLMCallRequest] = []

    def prompt_budget(self, reserve_output_tokens: int | None = None) -> int:
        del reserve_output_tokens
        return self._budget

    @property
    def default_max_tokens(self) -> int:
        return 4_096

    @property
    def max_items_per_batch(self) -> int:
        return self._max_items

    def profile_fingerprint(self) -> dict[str, Any]:
        if self._extra_fp is not None:
            return dict(self._extra_fp)
        return {"kind": "budget-test", "model": "budget-model"}

    def complete_json(self, request: LLMCallRequest) -> LLMCallResult:
        self.requests.append(request)
        check = check_request_budget(
            request, budget=self._budget, fingerprint=self.profile_fingerprint()
        )
        if isinstance(check, str):
            return LLMCallResult(ok=False, error=check)
        payload = self._replies.pop(0) if self._replies else {}
        return LLMCallResult(
            ok=True,
            raw_text=json.dumps(payload),
            parsed_json=payload,
            json_valid=True,
            prompt_tokens=sum(check),
            completion_tokens=40,
        )

    def close(self) -> None:
        return None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        del exc_type, exc, traceback
        self.close()


class _StubBridge:
    def __init__(
        self,
        *,
        mqc_replies: list[dict[str, Any]] | None = None,
        write_replies: list[dict[str, Any]] | None = None,
    ) -> None:
        self._mqc = list(mqc_replies or ())
        self._writes = list(write_replies or ())
        self.write_paths: list[Path] = []
        self.contract = None

    def memory_quality_check(self) -> dict[str, Any]:
        return self._mqc.pop(0)

    def write_handoff(self, path: Path, *, commit: bool = True) -> dict[str, Any]:
        del commit
        self.write_paths.append(path)
        return self._writes.pop(0) if self._writes else {"ok": True, "state": "written"}

    def route_index_refresh(self, *, dry_run: bool = False) -> dict[str, Any]:
        del dry_run
        return {"ok": True}


def test_coherence_one_based_judgment_index_structured_legacy_and_scratch_binding() -> None:
    cands = [
        {"sourceFile": "src/first.py", "onboardingFile": "src/first.py.md", "classification": "c"},
        {
            "sourceFile": "src/second.py",
            "onboardingFile": "src/second.py.md",
            "classification": "c",
        },
        {"sourceFile": "src/third.py", "onboardingFile": "src/third.py.md", "classification": "c"},
    ]
    # 1-based where_index: 1 -> index 0, len(cands)=3 -> index 2; 0/4/bool ignored -> all fallback.
    assert [
        c["sourceFile"]
        for c in s3_coh._offending_candidates(
            cands, [{"where_section": "judgments", "where_index": 1}]
        )
    ] == ["src/first.py"]
    assert [
        c["sourceFile"]
        for c in s3_coh._offending_candidates(
            cands, [{"where_section": "judgments", "where_index": 3}]
        )
    ] == ["src/third.py"]
    assert [
        c["sourceFile"]
        for c in s3_coh._offending_candidates(
            cands, [{"where_section": "judgments", "where_index": 0}]
        )
    ] == ["src/first.py", "src/second.py", "src/third.py"]
    assert [
        c["sourceFile"]
        for c in s3_coh._offending_candidates(
            cands, [{"where_section": "judgments", "where_index": True}]
        )
    ] == ["src/first.py", "src/second.py", "src/third.py"]
    # Legacy where="judgments[N]" also resolves 1-based and rejects 0 / non-ASCII / unclosed.
    assert [
        c["sourceFile"]
        for c in s3_coh._offending_candidates(cands, [{"where": "judgments[1].evidenceRef"}])
    ] == ["src/first.py"]
    assert [
        c["sourceFile"] for c in s3_coh._offending_candidates(cands, [{"where": "judgments[3]"}])
    ] == ["src/third.py"]
    assert s3_coh._judgment_index_from_problem({"where": "judgments[0]"}, 3) is None
    assert s3_coh._judgment_index_from_problem({"where": "judgments[²]"}, 3) is None
    assert s3_coh._judgment_index_from_problem({"where": "judgments[2"}, 3) is None
    # Scratch coherence publish emits 1-based judgments[1]/judgments[2] matching _offending_candidates.
    _, _, err = cb._validate_one_judgment(cast(Any, object()), 2, {"bad": True})
    assert err is not None and err["where"] == "judgments[2]"
    assert [c["sourceFile"] for c in s3_coh._offending_candidates(cands, [err])] == [
        "src/second.py"
    ]


def _seed_committed_sidecars(tmp_path: Path) -> tuple[Path, cp_draft.HandoffDraft]:
    mem = tmp_path / "mem"
    inv_dir = mem / "knowledge" / "invariants"
    sc_src = mem / "onboarding" / "src" / "alpha.py.json"
    sc_tst = mem / "onboarding" / "tests" / "test_alpha.py.json"
    sc_oth = mem / "onboarding" / "src" / "unrelated.py.json"
    for p in (inv_dir, sc_src.parent, sc_tst.parent):
        p.mkdir(parents=True, exist_ok=True)
    (inv_dir / "INV-AAA111-rule.json").write_text(
        json.dumps({"id": "INV-AAA111", "statement": "Alpha invariant.", "revision": 2}),
        encoding="utf-8",
    )
    sc_src.write_text(
        json.dumps(
            {
                "path": "src/alpha.py",
                "realizes": [
                    {
                        "id": "RLZ-111AAA",
                        "invariant": "INV-AAA111",
                        "anchor": {"locator": {"kind": "symbol", "name": "run_alpha"}},
                        "rationale": "Enforces alpha rule.",
                        "role": "enforcement",
                    },
                    {
                        "id": "RLZ-999ZZZ",
                        "invariant": "INV-OTHER9",
                        "anchor": {"locator": {"kind": "symbol", "name": "other"}},
                        "rationale": "Unrelated.",
                    },
                ],
                "proves": [],
            }
        ),
        encoding="utf-8",
    )
    sc_tst.write_text(
        json.dumps(
            {
                "path": "tests/test_alpha.py",
                "realizes": [],
                "proves": [
                    {
                        "id": "PRF-222BBB",
                        "invariant": "INV-AAA111",
                        "anchor": {"locator": {"kind": "symbol", "name": "test_alpha"}},
                        "facet": "Proves alpha rule.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    sc_oth.write_text(
        json.dumps(
            {
                "path": "src/unrelated.py",
                "realizes": [{"id": "RLZ-888YYY", "invariant": "INV-OTHER9"}],
            }
        ),
        encoding="utf-8",
    )
    draft = cp_draft.HandoffDraft(
        entries=[{"id": "s2-stale-draft-handle", "statement": "Pre-commit handle."}],
        history=[{"subject": "INV-AAA111", "disposition": "no_impact", "reason": "r"}],
    )
    return mem, draft


def test_select_affected_committed_loads_stored_sidecar_entries_and_confines_symlinks(
    tmp_path: Path,
) -> None:
    mem, draft = _seed_committed_sidecars(tmp_path)
    aff_inv = s3_mqc._select_affected_committed(
        mem, draft, [{"code": "knowledge-item-open", "subject": "INV-AAA111"}]
    )
    assert [(e["id"], e["kind"], e["path"]) for e in aff_inv["entries"]] == [
        ("RLZ-111AAA", "realizes", "src/alpha.py"),
        ("PRF-222BBB", "proves", "tests/test_alpha.py"),
    ]
    assert [r["id"] for r in aff_inv["records"]] == ["INV-AAA111"]
    assert [h["subject"] for h in aff_inv["history"]] == ["INV-AAA111"]
    aff_rlz = s3_mqc._select_affected_committed(
        mem, draft, [{"code": "stale-anchor", "itemId": "RLZ-111AAA", "path": "src/alpha.py"}]
    )
    assert [e["id"] for e in aff_rlz["entries"]] == ["RLZ-111AAA"]
    aff_card = s3_mqc._select_affected_committed(
        mem, draft, [{"code": "card-stale", "document": "onboarding/src/alpha.py.md"}]
    )
    assert {e["id"] for e in aff_card["entries"]} == {"RLZ-111AAA", "RLZ-999ZZZ"}
    outside = tmp_path / "outside.json"
    outside.write_text('{"realizes":[]}', encoding="utf-8")
    (mem / "onboarding" / "src" / "evil.py.json").symlink_to(outside)
    with pytest.raises(cp_cfg.HarnessAbort) as exc:
        s3_mqc._select_affected_committed(
            mem, draft, [{"code": "card-stale", "document": "onboarding/src/evil.py.md"}]
        )
    assert exc.value.stop_reason == cp_cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT


def _assert_coherence_packed_ground_truth(cfg: cp_cfg.PipelineConfig) -> None:
    cands = [
        {"sourceFile": "src/a.py", "onboardingFile": "src/a.py.md", "classification": "c"},
        {"sourceFile": "src/b.py", "onboardingFile": "src/b.py.md", "classification": "c"},
    ]
    big_diff = " ".join(f"tok_a_{i}" for i in range(600))
    truth = {
        ("src/a.py", "src/a.py.md"): _truth("src/a.py", big_diff),
        ("src/b.py", "src/b.py.md"): _truth("src/b.py", big_diff.replace("tok_a_", "tok_b_")),
    }
    coh_replies = [
        {
            "judgments": [
                {
                    **cands[i],
                    "disposition": "reconciled",
                    "rationale": f"ok {i}",
                    "evidenceRef": f"code:{cands[i]['sourceFile']}",
                }
            ]
        }
        for i in (0, 1)
    ]
    coh_be = _BudgetBackend(coh_replies, budget=3_600, max_items=8)
    coh_client = BatchModelClient(backend=coh_be, system_prompt="sys")
    ctx_coh = s3_pub.Stage3Inputs(
        cfg=cfg,
        stage0=_stage0(),
        stage1=Stage1Result(),
        stage2=Stage2Result(),
        bridge=cast(InProcessARBridge, _StubBridge()),
        client=coh_client,
        draft=cp_draft.HandoffDraft(),
        provenance=cp_draft.ProvenanceLedger(),
    )
    coh_env = s3_coh._CoherenceEnv(changed_mem=[], summaries={}, truth_by_pair=truth)
    judged = s3_coh._judge_coherence_batches(ctx_coh, cands, coh_env)
    assert len(judged) == 2 and len(coh_be.requests) == 2
    assert coh_client.telemetry.slice_overflows == 0 and coh_client.telemetry.batch_halvings == 0
    tiny_be = _BudgetBackend([], budget=600, max_items=8)
    ctx_tiny = s3_pub.Stage3Inputs(
        cfg=cfg,
        stage0=_stage0(),
        stage1=Stage1Result(),
        stage2=Stage2Result(),
        bridge=cast(InProcessARBridge, _StubBridge()),
        client=BatchModelClient(backend=tiny_be, system_prompt="sys"),
        draft=cp_draft.HandoffDraft(),
        provenance=cp_draft.ProvenanceLedger(),
    )
    with pytest.raises(cp_cfg.HarnessAbort) as ab:
        s3_coh._judge_coherence_batches(ctx_tiny, [cands[0]], coh_env)
    assert ab.value.stop_reason == cp_cfg.StopReason.SLICE_OVERFLOW and tiny_be.requests == []


def _seed_mqc_budget_records(cfg: cp_cfg.PipelineConfig) -> tuple[Path, dict[str, Any]]:
    inv_dir, sc_dir = (
        cfg.memory_root / "knowledge" / "invariants",
        cfg.memory_root / "onboarding" / "src",
    )
    inv_dir.mkdir(parents=True, exist_ok=True)
    sc_dir.mkdir(parents=True, exist_ok=True)
    for tag, iid, rid in (("a", "INV-AAA111", "RLZ-AAA111"), ("b", "INV-BBB222", "RLZ-BBB222")):
        long_stmt = " ".join(f"rule_{tag}_{i}" for i in range(700))
        (inv_dir / f"{iid}.json").write_text(
            json.dumps({"id": iid, "statement": long_stmt, "revision": 1}), encoding="utf-8"
        )
        (sc_dir / f"{tag}.py.json").write_text(
            json.dumps(
                {
                    "path": f"src/{tag}.py",
                    "realizes": [
                        {
                            "id": rid,
                            "invariant": iid,
                            "rationale": f"rationale {tag}",
                            "anchor": {"locator": {"kind": "file"}},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
    r1_handoff = cfg.out_dir / "handoff-mqc-r1.json"
    r1_handoff.write_text('{"sentinel":"round-1"}\n', encoding="utf-8")
    mqc_bad = {
        "ok": False,
        "blockingCount": 2,
        "repairFindings": [
            {
                "check": "knowledge",
                "code": "knowledge-item-open",
                "item": iid,
                "document": f"knowledge/invariants/{iid}.json",
                "reason": f"Open invariant {iid}",
            }
            for iid in ("INV-AAA111", "INV-BBB222")
        ],
    }
    return r1_handoff, mqc_bad


def test_packed_batches_budget_coherence_ground_truth_and_mqc_affected_and_refusals(
    tmp_path: Path,
) -> None:
    cfg = _cfg(tmp_path)
    _assert_coherence_packed_ground_truth(cfg)
    r1_handoff, mqc_bad = _seed_mqc_budget_records(cfg)
    mqc_be = _BudgetBackend(
        [
            {
                "upsert_history": [
                    {"subject": "INV-AAA111", "disposition": "no_impact", "reason": "ok a"}
                ]
            },
            {
                "upsert_history": [
                    {"subject": "INV-BBB222", "disposition": "no_impact", "reason": "ok b"}
                ]
            },
        ],
        budget=4_500,
        max_items=8,
    )
    mqc_client = BatchModelClient(backend=mqc_be, system_prompt="sys")
    bridge = _StubBridge(mqc_replies=[mqc_bad, {"ok": True, "blockingCount": 0}])
    ctx_mqc = s3_pub.Stage3Inputs(
        cfg=cfg,
        stage0=_stage0(),
        stage1=Stage1Result(),
        stage2=Stage2Result(),
        bridge=cast(InProcessARBridge, bridge),
        client=mqc_client,
        draft=cp_draft.HandoffDraft(),
        provenance=cp_draft.ProvenanceLedger(),
    )
    s3_mqc._run_mqc_gate(ctx_mqc, round_num=2)
    assert len(mqc_be.requests) == 2 and mqc_client.telemetry.slice_overflows == 0
    assert [r.slice_key for r in mqc_be.requests] == [
        "stage3_mqc_repair:r2_b1_of_2",
        "stage3_mqc_repair:r2_b2_of_2",
    ]
    assert all("Round: 2" in r.user_prompt for r in mqc_be.requests)
    assert "RLZ-AAA111" in mqc_be.requests[0].user_prompt
    assert "RLZ-BBB222" in mqc_be.requests[1].user_prompt
    assert all(p.name == "handoff-mqc-r2.json" for p in bridge.write_paths)
    assert json.loads(r1_handoff.read_text("utf-8")) == {"sentinel": "round-1"}


def test_mqc_dynamic_repacking_accounts_for_growing_previous_write_refusals(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    # 3 small findings fit initially in 2 batches ([f1], [f2, f3]) under max_items=2;
    # batch 1 fails with a large write refusal that makes [f2, f3] + previous_write_refusals exceed
    # budget -> run_packed_batches repacks [f2, f3] into [f2] and [f3] before calling the model!
    big_refusal = "refusal_token " * 320
    mqc_bad = {
        "ok": False,
        "blockingCount": 3,
        "repairFindings": [
            {"check": "knowledge", "code": "k", "item": "INV-111AAA", "reason": "a " * 90},
            {"check": "knowledge", "code": "k", "item": "INV-222BBB", "reason": "b " * 90},
            {"check": "knowledge", "code": "k", "item": "INV-333CCC", "reason": "c " * 90},
        ],
    }
    mqc_ok = {"ok": True, "blockingCount": 0}
    be = _BudgetBackend(
        [
            {
                "upsert_history": [
                    {"subject": "INV-111AAA", "disposition": "no_impact", "reason": "r1"}
                ]
            },
            {
                "upsert_history": [
                    {"subject": "INV-111AAA", "disposition": "no_impact", "reason": "r1b"}
                ]
            },
            {
                "upsert_history": [
                    {"subject": "INV-222BBB", "disposition": "no_impact", "reason": "r2"}
                ]
            },
            {
                "upsert_history": [
                    {"subject": "INV-333CCC", "disposition": "no_impact", "reason": "r3"}
                ]
            },
        ],
        budget=2_050,
        max_items=2,
    )
    bridge = _StubBridge(
        mqc_replies=[mqc_bad, mqc_ok],
        write_replies=[
            {"ok": False, "state": "refused", "problems": [{"message": big_refusal}]},
            {"ok": True, "state": "written"},
            {"ok": True, "state": "written"},
            {"ok": True, "state": "written"},
        ],
    )
    client = BatchModelClient(backend=be, system_prompt="sys")
    ctx = s3_pub.Stage3Inputs(
        cfg=cfg,
        stage0=_stage0(),
        stage1=Stage1Result(),
        stage2=Stage2Result(),
        bridge=cast(InProcessARBridge, bridge),
        client=client,
        draft=cp_draft.HandoffDraft(),
        provenance=cp_draft.ProvenanceLedger(),
    )
    s3_mqc._run_mqc_gate(ctx, round_num=3)
    assert client.telemetry.slice_overflows == 0
    assert client.telemetry.batch_halvings == 0
    assert any("previous_write_refusals" in r.user_prompt for r in be.requests[1:])


def test_scoped_repair_plan_fast_fails_on_unresolved_row_ids(tmp_path: Path) -> None:
    mem = tmp_path / "mem"
    hdir = mem / "knowledge" / "history"
    hdir.mkdir(parents=True, exist_ok=True)
    (hdir / "2027-01-01-leaf.json").write_text(
        json.dumps(
            {
                "rows": [
                    {"id": "ROW-VALID1", "subject": "INV-AAA111"},
                    {"id": "ROW-EMPTY1", "subject": ""},
                ]
            }
        ),
        encoding="utf-8",
    )
    verdict = sr.RepairVerdictSpec(
        review_round=1,
        repair_round=2,
        expected_memory_tree="a" * 40,
        expected_code_tree="b" * 40,
        checkpoint_path=tmp_path / "ckpt.json",
        verdict_ref="v.md",
        verdict_file_path=tmp_path / "v.md",
        remaining_finding_ids=("MF-1",),
        sealed_findings=(
            sr.SealedFindingSpec(
                "MF-1",
                "Update history rows.",
                (
                    RepairDirective(action="update_history", target="ROW-VALID1", reason="ok"),
                    RepairDirective(action="update_history", target="ROW-GHOST9", reason="missing"),
                    RepairDirective(action="update_history", target="ROW-EMPTY1", reason="no subj"),
                ),
            ),
        ),
    )
    with pytest.raises(cp_cfg.HarnessAbort) as ab:
        sr.plan_scoped_repair(mem, verdict)
    assert ab.value.stop_reason == cp_cfg.StopReason.REPAIR_TARGET_VIOLATION
    assert "ROW-GHOST9" in ab.value.detail
    assert "ROW-EMPTY1" in ab.value.detail
    assert "ROW-VALID1" not in ab.value.detail


def _assert_finalize_redacts_custom_fp(tmp_path: Path, secret_a: str) -> None:
    cfg = _cfg(tmp_path)
    out = cp_orch.OutputPaths.from_dir(cfg.out_dir)
    custom_be = _BudgetBackend([], extra_fp={"kind": "custom", "extraBody": {"token": secret_a}})
    client = BatchModelClient(backend=custom_be, system_prompt="sys")
    run_res = cp_orch.CurationRunResult(True, "completed", "completed", "run-1", "L123")
    bridge_stub = type("_Br", (), {"stats": type("_St", (), {"summary": lambda _s: {}})()})()
    env = cp_orch._StageExecEnv(
        cfg,
        cast(InProcessARBridge, bridge_stub),
        custom_be,
        client,
        cp_draft.HandoffDraft(),
        cp_draft.ProvenanceLedger(),
        "sys",
        {},
        run_res,
    )
    cp_orch._finalize_run(env, out)
    prov_text = out.provenance.read_text(encoding="utf-8")
    assert secret_a not in prov_text
    assert json.loads(prov_text)["profileFingerprint"]["extraBody"]["keys"] == ["token"]


def test_extra_body_fingerprint_redaction_in_backend_overflow_and_provenance(
    tmp_path: Path,
) -> None:
    secret_a, secret_b = "sk-live-super-secret-token-998877", "bearer-nested-header-secret-554433"
    extra_1 = {"top_k": 20, "auth_token": secret_a, "nested": {"authorization": secret_b}}
    extra_2 = {**extra_1, "top_k": 40}
    prof_kw: dict[str, Any] = dict(
        base_url="http://127.0.0.1:18080/v1",
        model="local-qwen",
        max_context=32_768,
        max_tokens=16_384,
    )
    be1 = OpenAICompatBackend(
        OpenAICompatProfileConfig(**prof_kw, extra_body=extra_1),
        transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
    )
    be2 = OpenAICompatBackend(
        OpenAICompatProfileConfig(**prof_kw, extra_body=extra_2),
        transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
    )
    fp1, fp2 = be1.profile_fingerprint(), be2.profile_fingerprint()
    raw_fp1 = json.dumps(fp1, sort_keys=True)
    assert secret_a not in raw_fp1 and secret_b not in raw_fp1
    assert fp1["extraBody"]["keys"] == ["auth_token", "nested", "top_k"]
    expected_sha = hashlib.sha256(
        json.dumps(dict(sorted(extra_1.items())), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert fp1["extraBody"]["sha256"] == expected_sha
    assert (
        fp1["extraBody"]["sha256"] != fp2["extraBody"]["sha256"] and fp1["sha256"] != fp2["sha256"]
    )
    assert sanitize_profile_fingerprint(fp1) == fp1
    assert sanitize_extra_body_for_fingerprint({}) == {
        "keys": [],
        "sha256": hashlib.sha256(b"{}").hexdigest(),
    }
    overflow_req = LLMCallRequest(
        call_id="ov-1",
        phase="stage2",
        slice_key="s1",
        system_prompt="sys",
        shared_prefix="word " * 15_000,
        user_prompt="u",
    )
    res_ov = be1.complete_json(overflow_req)
    assert not res_ov.ok and (res_ov.error or "").startswith("slice_overflow:")
    assert secret_a not in (res_ov.error or "") and secret_b not in (res_ov.error or "")
    assert fp1["sha256"] in (res_ov.error or "")
    direct_err = check_request_budget(
        overflow_req, budget=100, fingerprint={"kind": "custom", "extraBody": {"token": secret_a}}
    )
    assert (
        isinstance(direct_err, str)
        and secret_a not in direct_err
        and '"keys":["token"]' in direct_err
    )
    direct_fp = profile_fingerprint_with_digest({"kind": "custom", "extraBody": {"k": secret_a}})
    assert secret_a not in json.dumps(direct_fp) and direct_fp["extraBody"]["keys"] == ["k"]
    _assert_finalize_redacts_custom_fp(tmp_path, secret_a)


def test_sigterm_guard_uninstall_clears_sigterm_received_state() -> None:
    with cp_lease.sigterm_guard():
        with pytest.raises(cp_lease.TerminationRequested):
            cp_lease._SIGTERM_STATE.handle(15, None)
        assert cp_lease.sigterm_received() is True
    assert cp_lease.sigterm_received() is False
    assert cp_lease._SIGTERM_STATE.sigterm_received is False
    assert cp_lease._SIGTERM_STATE.sigterm_received_at is None
