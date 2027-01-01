"""Core unit tests for prompts, batching, assembler, alignments, bridge, stage 0, and orchestrator."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast, get_args

import httpx
import pytest
from agents_remember.application.citation_fix_converted import converted_citation_fix
from agents_remember.application.curation_pipeline import (
    ar_bridge,
)
from agents_remember.application.curation_pipeline.ar_bridge import (
    InProcessARBridge,
)
from agents_remember.application.curation_pipeline.backends.openai_compat import (
    OpenAICompatBackend,
)
from agents_remember.application.curation_pipeline.backends.token_gate import count_tokens
from agents_remember.application.curation_pipeline.batching import (
    OUTPUT_TOKENS_CARD,
    OUTPUT_TOKENS_INVARIANT,
    BatchExecutionConfig,
    BatchModelClient,
    DualBoundSpec,
    _is_diff_header,
    execute_batched_items,
    max_items_by_output_budget,
    normalize_quote_line,
    pack_batches,
    validate_quote_grounding,
)
from agents_remember.application.curation_pipeline.config import (
    HarnessAbort,
    PipelineARSettings,
    PipelineConfig,
    StopReason,
    merge_strip_roots,
)
from agents_remember.application.curation_pipeline.draft import (
    CallOrigin,
    EmittedBatch,
    HandoffDraft,
    PatchScope,
    ProvenanceLedger,
    apply_repair_patch,
    apply_scoped_repair_patch,
    register_emitted,
    write_strict_handoff,
)
from agents_remember.application.curation_pipeline.orchestrator import run_curation_pipeline
from agents_remember.application.curation_pipeline.post_mqc_checkpoint import (
    CheckpointBuildInputs,
    build_post_mqc_checkpoint,
    write_post_mqc_checkpoint,
)
from agents_remember.application.curation_pipeline.prompts import (
    CANONICAL_VOCABULARIES,
    StagePromptContext,
    build_stage1_cards_prompt,
    build_stage2a_knowledge_prompt,
    build_stage2b_prompt,
    build_stage3_coherence_prompt,
    build_stage3_repair_prompt,
    build_system_contract,
    contract_sha256,
    sanitize_prompt_value,
)
from agents_remember.application.curation_pipeline.stage0 import prep as stage0_prep
from agents_remember.application.curation_pipeline.stage0.prep import (
    SharedPrefixInputs,
    Stage0State,
    build_shared_prefix_if_fits,
    scan_test_files,
    validate_bundle_worklist_kinds,
    verify_registry_kinds,
)
from agents_remember.application.curation_pipeline.stage1 import cards as stage1_cards
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage1.renderer import (
    check_overview_citations_at_end,
    relocate_overview_r80_7_citations,
)
from agents_remember.application.curation_pipeline.stage2 import knowledge as stage2_knowledge
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.candidate_briefs import (
    MAX_CANDIDATE_BRIEF_CHARS,
    build_invariant_candidate_briefs,
)
from agents_remember.application.curation_pipeline.stage2.closure import (
    align_unreanchored_moved_rows,
    cleanup_superseded_same_file_hunks,
    sanitize_dependent_record,
    sanitize_keep_row,
    sync_attached_invariant_covers,
    sync_family_member_routes,
)
from agents_remember.application.curation_pipeline.stage2.dtos import (
    EvidenceRef,
    LocalHandleAllocator,
    ProposalRef,
    StoredId,
)
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    Stage2Inputs,
    Stage2Result,
)
from agents_remember.application.curation_pipeline.stage3.mqc import (
    extract_structured_mqc_findings,
)
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleRequest,
    build_for_request,
)
from agents_remember.application.knowledge_writer.handoff import WRITER_OWNED_FIELDS
from agents_remember.models.curation_pipeline import (
    DEFAULT_MAX_ITEMS_PER_BATCH_HOST_SEAT,
    DEFAULT_MAX_ITEMS_PER_BATCH_OPENAI,
    LLMCallResult,
    OpenAICompatProfileConfig,
)
from agents_remember.models.knowledge.effect import ADMITTED_EFFECT_LABELS
from agents_remember.models.knowledge_files.history import (
    FAMILY_DISPOSITIONS,
    INVARIANT_DISPOSITIONS,
    MEMBERSHIP_DISPOSITIONS,
    MOVED_REANCHOR_REQUIREMENT,
    ONBOARDING_DISPOSITIONS,
    PLANNED_DISPOSITIONS,
    RECONSIDER_DISPOSITIONS,
    RECORD_DISPOSITIONS,
)
from agents_remember.models.knowledge_files.records import WEAKNESS_KINDS
from agents_remember.models.knowledge_files.shapes import (
    DecisionCriterion,
    FamilyCriterion,
    InvariantCriterion,
)
from agents_remember.models.knowledge_files.sidecars import RealizationRole
from agents_remember.models.lifecycles.curator_coherence import CuratorDisposition
from curation_pipeline_test_support import (
    _make_cfg,
    _real_bundle_fixture,
    _ScriptedBackend,
    _StubBridge,
)


def test_system_contract_vocabularies_match_ar_literals_and_token_budget() -> None:
    expected = {
        "effect_labels": set(ADMITTED_EFFECT_LABELS),
        "invariant_dispositions": set(INVARIANT_DISPOSITIONS),
        "family_dispositions": set(FAMILY_DISPOSITIONS),
        "onboarding_dispositions": set(ONBOARDING_DISPOSITIONS),
        "membership_dispositions": set(MEMBERSHIP_DISPOSITIONS),
        "record_dispositions": set(RECORD_DISPOSITIONS),
        "planned_dispositions": set(PLANNED_DISPOSITIONS),
        "reconsider_dispositions": set(RECONSIDER_DISPOSITIONS),
        "invariant_criteria": {str(x) for x in get_args(InvariantCriterion)},
        "family_criteria": {str(x) for x in get_args(FamilyCriterion)},
        "decision_criteria": {str(x) for x in get_args(DecisionCriterion)},
        "realization_roles": {str(x) for x in get_args(RealizationRole)},
        "weakness_kinds": set(WEAKNESS_KINDS),
        "curator_dispositions": {str(x) for x in get_args(CuratorDisposition)},
        "writer_owned_fields": set(WRITER_OWNED_FIELDS),
    }
    for key, literal_set in expected.items():
        assert set(CANONICAL_VOCABULARIES[key]) == literal_set, f"drift in {key}"

    contract = build_system_contract()
    tok = count_tokens(contract)
    assert 600 <= tok <= 2_500, f"unexpected system contract token count: {tok}"
    assert len(contract_sha256()) == 64


def _build_all_prompts_for_root(root: Path, ts: str, digest: str) -> tuple[str, str, str, str, str]:
    strip = (str(root),)
    p1 = build_stage1_cards_prompt(
        [{"id": "onboarding/a.md", "path": f"{root}/onboarding/a.md", "ts": ts}],
        strip_roots=strip,
    )
    ctx = StagePromptContext(
        leaf_id="261210-GCP-L3",
        task_doc_ref="leaf.json",
        strip_roots=strip,
        verified_tests={"tests/t.py": ["tests/t.py::test_a"]},
    )
    p2a = build_stage2a_knowledge_prompt(
        "invariants",
        [{"id": "INV-1", "loc": f"{root}/src/a.py", "sha": digest}],
        ctx,
    )
    p2b = build_stage2b_prompt(
        "dependents",
        [{"id": "DPD-1", "doc": f"{root}/docs/a.md", "at": ts}],
        ctx,
    )
    p3r = build_stage3_repair_prompt(
        stage_label="MQC",
        round_num=1,
        payload={
            "problems": [f"err at {root}/x.json"],
            "affected": {},
            "context": {"digest": digest, "at": ts},
        },
        strip_roots=strip,
    )
    p3c = build_stage3_coherence_prompt(
        [{"sourceFile": "src/a.py", "onboardingFile": f"{root}/onboarding/a.md"}],
        changed_memory_files=[f"{root}/onboarding/a.md"],
        summaries={"digest": digest, "at": ts},
        strip_roots=strip,
    )
    return p1, p2a, p2b, p3r, p3c


def _kv_cache_prompt_cases() -> list[tuple[str, str, str, str]]:
    kv_ctx = StagePromptContext(
        leaf_id="261210-GCP-L3",
        task_doc_ref="leaf.json",
        verified_tests={"tests/t.py": ["tests/t.py::test_a"]},
        invariant_briefs=[{"id": "INV-1", "statement": "Keep invariants grounded."}],
    )
    shared = {"leaf_id": "SHARED", "verified_tests": {"tests/t.py": ["tests/t.py::test_a"]}}
    return [
        (
            "stage1_clean",
            build_stage1_cards_prompt([{"card": "onboarding/a.md", "body": "alpha"}]),
            build_stage1_cards_prompt([{"card": "onboarding/b.md", "body": "beta"}]),
            "--- CARDS ---",
        ),
        (
            "stage1_stale",
            build_stage1_cards_prompt([{"card": "onboarding/a.md", "judgment_anchors": ["1"]}]),
            build_stage1_cards_prompt([{"card": "onboarding/b.md", "judgment_anchors": ["2"]}]),
            "--- CARDS ---",
        ),
        (
            "stage1_retry_prefix",
            build_stage1_cards_prompt(
                [{"card": "onboarding/a.md", "existing_markdown": "# Stable\n"}],
                retry_error="first error",
            ),
            build_stage1_cards_prompt(
                [{"card": "onboarding/a.md", "existing_markdown": "# Stable\n"}],
                retry_error="second error",
            ),
            "PREVIOUS ERROR:",
        ),
        *[
            (
                f"stage2a_{kind}",
                build_stage2a_knowledge_prompt(kind, [{"id": f"{kind}-1", "body": "a"}], kv_ctx),
                build_stage2a_knowledge_prompt(kind, [{"id": f"{kind}-2", "body": "b"}], kv_ctx),
                "Expected IDs:",
            )
            for kind in ("invariants", "same_file", "unexplained")
        ],
        *[
            (
                f"stage2b_{kind}",
                build_stage2b_prompt(kind, [{"id": f"{kind}-1", "body": "a"}], kv_ctx),
                build_stage2b_prompt(kind, [{"id": f"{kind}-2", "body": "b"}], kv_ctx),
                "Expected IDs:",
            )
            for kind in ("families", "dependents", "misc")
        ],
        (
            "stage3_repair",
            build_stage3_repair_prompt(
                stage_label="MQC",
                round_num=1,
                payload={
                    "problems": ["missing cover"],
                    "affected": {"id": "VAR_A"},
                    "context": shared,
                },
            ),
            build_stage3_repair_prompt(
                stage_label="MQC",
                round_num=2,
                payload={
                    "problems": ["stale family"],
                    "affected": {"id": "VAR_B"},
                    "context": shared,
                },
            ),
            "Round:",
        ),
    ]


def _assert_kv_cache_static_prefixes() -> None:
    for label, prompt_1, prompt_2, boundary in _kv_cache_prompt_cases():
        prefix_1, sep_1, tail_1 = prompt_1.partition(boundary)
        prefix_2, sep_2, tail_2 = prompt_2.partition(boundary)
        assert sep_1 == boundary and sep_2 == boundary, f"{label}: missing boundary {boundary!r}"
        assert len(prefix_1) > 80, f"{label}: static prefix unexpectedly short"
        assert prefix_1.encode("utf-8") == prefix_2.encode("utf-8"), (
            f"{label}: static prefix bytes diverged across batches"
        )
        assert tail_1 != tail_2, f"{label}: variable tails should differ across batches"
        if label.startswith("stage2a_"):
            assert "--- SHARED CONTEXT ---" in prefix_1 and "--- INPUTS ---" in tail_1
        elif label.startswith("stage2b_"):
            assert "--- INPUTS ---" in tail_1
        elif label == "stage3_repair":
            assert "--- SHARED CONTEXT ---" in prefix_1 and "SHARED" in prefix_1
            assert "--- PROBLEMS & AFFECTED ---" in tail_1 and "Round: 1" in f"{sep_1}{tail_1}"
            assert prompt_1.find("SHARED") < prompt_1.find("VAR_A")


def test_prompt_determinism_across_two_temp_roots(tmp_path: Path) -> None:
    root_a = tmp_path / "run-alpha-1111"
    root_b = tmp_path / "run-beta-9999"
    prompts_a = _build_all_prompts_for_root(root_a, "2026-12-11T10:00:00Z", "a" * 64)
    prompts_b = _build_all_prompts_for_root(root_b, "2026-12-11T15:30:45Z", "f" * 64)
    assert prompts_a == prompts_b
    for prompt in prompts_a:
        assert str(root_a) not in prompt
        assert str(root_b) not in prompt
    # Source evidence and diffs (including Stage 1 source_diffs) remain verbatim even when strip_roots matches.
    preserved = sanitize_prompt_value(
        {
            "diffs": {"a.py": '+ROOT = "/tmp/work"'},
            "source_diffs": {"a.py": '+ROOT = "/tmp/work"'},
        },
        strip_roots=("/tmp/work",),
    )
    assert preserved == {
        "diffs": {"a.py": '+ROOT = "/tmp/work"'},
        "source_diffs": {"a.py": '+ROOT = "/tmp/work"'},
    }
    _assert_kv_cache_static_prefixes()


def test_dual_bound_packing_output_cap_and_overbudget_fail_closed() -> None:
    assert max_items_by_output_budget(8_192, OUTPUT_TOKENS_INVARIANT) == 3
    items = [{"id": f"INV-{i}", "body": "x" * 100} for i in range(10)]
    batches = pack_batches(
        items,
        render_item=json.dumps,
        spec=DualBoundSpec(
            prompt_budget=100_000,
            overhead_tokens=2_000,
            max_output_tokens=8_192,
            est_output_per_item=OUTPUT_TOKENS_INVARIANT,
            max_items_per_batch=16,
            label="invariants",
        ),
    )
    assert [len(b) for b in batches] == [3, 3, 3, 1]

    # Single oversized item fails closed with SLICE_OVERFLOW (never truncates).
    huge = [{"id": "INV-HUGE", "body": "word " * 12_000}]
    with pytest.raises(HarnessAbort) as exc:
        pack_batches(
            huge,
            render_item=json.dumps,
            spec=DualBoundSpec(
                prompt_budget=8_192,
                overhead_tokens=2_000,
                max_output_tokens=4_096,
                est_output_per_item=OUTPUT_TOKENS_INVARIANT,
                max_items_per_batch=4,
                label="huge",
            ),
        )
    assert exc.value.stop_reason is StopReason.SLICE_OVERFLOW

    # BatchModelClient pre-call budget check fails closed without calling backend.
    backend = _ScriptedBackend(replies=[], budget=500)
    client = BatchModelClient(backend=backend, system_prompt="sys " * 200)
    with pytest.raises(HarnessAbort) as call_exc:
        client.call_json(phase="p", slice_label="s", user_prompt="u " * 400)
    assert call_exc.value.stop_reason is StopReason.SLICE_OVERFLOW
    assert client.telemetry.slice_overflows == 1
    assert backend.requests == []
    _assert_strict_max_items_per_batch_enforcement()


def _assert_strict_max_items_per_batch_enforcement() -> None:
    """Strict max_items_per_batch holds across same_file & unexplained with/without/overflow prefix."""
    assert not hasattr(BatchExecutionConfig, "max_items_multiplier")
    pctx = StagePromptContext(leaf_id="261210-GCP-L3", task_doc_ref="leaf.json")
    dummy_cfg = PipelineConfig(
        contract_path=Path("/tmp/c.md"),
        code_root=Path("/tmp/code"),
        memory_root=Path("/tmp/mem"),
        out_dir=Path("/tmp/out"),
        config_path=Path("/tmp/cfg.json"),
        ar=PipelineARSettings(repo_id="agents-remember"),
    )
    cases = (
        (1, 3, [1, 1, 1], False),
        (1, 3, [1, 1, 1], True),
        (DEFAULT_MAX_ITEMS_PER_BATCH_OPENAI, 9, [4, 4, 1], False),
        (DEFAULT_MAX_ITEMS_PER_BATCH_OPENAI, 9, [4, 4, 1], True),
        (DEFAULT_MAX_ITEMS_PER_BATCH_HOST_SEAT, 18, [16, 2], False),
        (DEFAULT_MAX_ITEMS_PER_BATCH_HOST_SEAT, 18, [16, 2], True),
    )
    for kind in ("same_file", "unexplained"):
        for cap, n_items, expected_sizes, use_shared in cases:
            items = [{"id": f"{kind}-{i}", "body": "x"} for i in range(n_items)]
            replies: list[LLMCallResult | dict[str, Any]] = []
            offset = 0
            for sz in expected_sizes:
                replies.append({"items": [{"id": f"{kind}-{offset + j}"} for j in range(sz)]})
                offset += sz
            be = _ScriptedBackend(replies=replies, budget=128_000, max_output=32_768, max_batch=cap)
            sh = "SHARED PREFIX CONTEXT" if use_shared else ""
            cl = BatchModelClient(backend=be, system_prompt="sys", shared_prefix=sh)
            s0 = Stage0State("L3", "leaf.json", "abc", {}, {}, {}, [], {}, shared_prefix=sh)
            inp = Stage2Inputs(dummy_cfg, s0, {}, cl, HandoffDraft(), ProvenanceLedger())
            stage2_knowledge.exec_stage2_batch(inp, kind, items, pctx, (lambda _i, _a: None,))
            assert len(be.requests) == len(expected_sizes)
            for req, exp_sz in zip(be.requests, expected_sizes, strict=True):
                payload_ids = json.loads(
                    req.user_prompt.split("Expected IDs: ", 1)[1].split(".\n", 1)[0]
                )
                assert len(payload_ids) == exp_sz <= cap
        # Prefix-overflow fallback path ALSO enforces strict max_items_per_batch (never multiplies).
        for cap, n_items, expected_sizes in (
            (1, 3, [1, 1, 1]),
            (DEFAULT_MAX_ITEMS_PER_BATCH_OPENAI, 6, [4, 2]),
        ):
            items = [
                {"id": f"ovf-{kind}-{i}", "diff": "+x\n", "_raw_diff": "+x\n"}
                for i in range(n_items)
            ]
            replies = []
            offset = 0
            for sz in expected_sizes:
                replies.append({"items": [{"id": f"ovf-{kind}-{offset + j}"} for j in range(sz)]})
                offset += sz
            be = _ScriptedBackend(replies=replies, budget=4_000, max_output=32_768, max_batch=cap)
            big_sh = "prefix " * 5_000
            cl = BatchModelClient(backend=be, system_prompt="sys", shared_prefix=big_sh)
            s0 = Stage0State("L3", "leaf.json", "abc", {}, {}, {}, [], {}, shared_prefix=big_sh)
            inp = Stage2Inputs(dummy_cfg, s0, {}, cl, HandoffDraft(), ProvenanceLedger())
            stage2_knowledge.exec_stage2_batch(inp, kind, items, pctx, (lambda _i, _a: None,))
            assert len(be.requests) == len(expected_sizes)
            for req, exp_sz in zip(be.requests, expected_sizes, strict=True):
                assert req.shared_prefix == ""
                payload_ids = json.loads(
                    req.user_prompt.split("Expected IDs: ", 1)[1].split(".\n", 1)[0]
                )
                assert len(payload_ids) == exp_sz <= cap


def test_execute_batched_items_omitted_id_single_reask_and_exhaustion() -> None:
    backend = _ScriptedBackend(
        replies=[
            {"items": [{"id": "A", "ok": True}]},
            {"items": [{"id": "B", "ok": True}]},
        ]
    )
    client = BatchModelClient(backend=backend, system_prompt="sys")
    resolved = execute_batched_items(
        client,
        [{"id": "A"}, {"id": "B"}],
        BatchExecutionConfig(
            phase="stage2a_invariants",
            build_prompt=lambda batch: json.dumps(list(batch)),
            est_output_per_item=OUTPUT_TOKENS_CARD,
            use_shared_prefix=False,
        ),
    )
    assert [item["id"] for item, _, _ in resolved] == ["A", "B"]
    assert client.telemetry.item_reasks == 1

    # Re-ask that still fails raises LLM_SCHEMA_INVALID.
    bad_backend = _ScriptedBackend(replies=[{"items": []}, {"items": [{"id": "WRONG"}]}])
    bad_client = BatchModelClient(backend=bad_backend, system_prompt="sys")
    with pytest.raises(HarnessAbort) as exc:
        execute_batched_items(
            bad_client,
            [{"id": "A"}],
            BatchExecutionConfig(
                phase="stage2a_invariants",
                build_prompt=lambda batch: json.dumps(list(batch)),
                est_output_per_item=OUTPUT_TOKENS_CARD,
                use_shared_prefix=False,
            ),
        )
    assert exc.value.stop_reason is StopReason.LLM_SCHEMA_INVALID


def _assert_diff_header_classification(multi_file: dict[str, str]) -> None:
    genuine_headers = [
        "diff --git a/gate.py b/gate.py",
        "index 1234567..abcdef0 100644",
        "index 1234567890..abcdef0123",
        "new file mode 100644",
        "deleted file mode 100644",
        "old mode 100644",
        "new mode 100755",
        "similarity index 95%",
        "dissimilarity index 12%",
        "rename from old.py",
        "rename to new.py",
        "copy from src.py",
        "copy to dst.py",
        "--- a/gate.py",
        "--- /dev/null",
        "+++ b/gate.py",
        "+++ /dev/null",
        "@@ -1,3 +1,5 @@ def compute_prompt_budget():",
        "@@ -20 +22,2 @@",
        r"\ No newline at end of file",
    ]
    for hdr in genuine_headers:
        assert _is_diff_header(hdr), f"expected diff header: {hdr!r}"
        assert not validate_quote_grounding(hdr, multi_file), f"header grounded: {hdr!r}"

    non_headers = [
        "--- custom divider line",
        "+++ custom banner line",
        "index = first..second",
        "index 123..456",
        "index ABCDEF0..1234567",
        "index 1234567..abcdef0 notamode",
        "diff --git onlyone",
        "diff --git  extra_space b",
        "@@ -1,2 +3,4",
        "@@ not a hunk @@",
        "new file mode abc",
        "similarity index high%",
        "rename from ",
    ]
    for line in non_headers:
        assert not _is_diff_header(line), f"code line misclassified as header: {line!r}"


def _assert_quote_grounding_boundaries(multi_file: dict[str, str]) -> None:
    assert not validate_quote_grounding("hallucinated_symbol_name()", multi_file)
    assert not validate_quote_grounding("abc", multi_file)
    assert not validate_quote_grounding("", multi_file)
    assert not validate_quote_grounding("   \n", multi_file)
    assert not validate_quote_grounding("def compute_prompt_budget(max_context: int) -> int:", "")
    assert not validate_quote_grounding(
        "index = first..second\ndef legacy_helper(value: int) -> int:",
        multi_file,
    )
    assert not validate_quote_grounding(
        "def modern_helper(value: int) -> int:\ndef second_file_fn(flag: bool) -> bool:",
        multi_file,
    )

    record_corpus = {
        "statement": "Gate checks require positive input.\nReject negative values immediately.",
    }
    assert validate_quote_grounding("require positive input", record_corpus, is_diff=False)
    assert validate_quote_grounding(
        "Gate checks require positive input.\nReject negative values immediately.",
        record_corpus,
        is_diff=False,
    )
    assert not validate_quote_grounding("equire positive", record_corpus, is_diff=False)
    assert not validate_quote_grounding("require positiv", record_corpus, is_diff=False)
    assert not validate_quote_grounding("positive", record_corpus, is_diff=False)


def test_quote_grounding_substring_exact_and_diff_prefixes() -> None:
    diff_corpus = (
        "diff --git a/gate.py b/gate.py\n"
        "old mode 100644\n"
        "new mode 100755\n"
        "index 1234567..abcdef0 100644\n"
        "--- a/gate.py\n"
        "+++ b/gate.py\n"
        "@@ -1,3 +1,5 @@ def compute_prompt_budget():\n"
        "+def compute_prompt_budget(max_context: int) -> int:\n"
        "+    return max_context - 4096\n"
        "+--- custom divider line\n"
        "+index = first..second\n"
        "@@ -20 +22,2 @@\n"
        "-def legacy_helper(value: int) -> int:\n"
        "+def modern_helper(value: int) -> int:\n"
        r"\ No newline at end of file" + "\n"
    )
    second_file_diff = (
        "diff --git a/other.py b/other.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/other.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def second_file_fn(flag: bool) -> bool:\n"
        "+    return not flag\n"
    )
    multi_file = {"gate.py": diff_corpus, "other.py": second_file_diff}

    assert validate_quote_grounding(
        "def compute_prompt_budget(max_context: int) -> int:", diff_corpus
    )
    assert validate_quote_grounding(
        "+def compute_prompt_budget(max_context: int) -> int:", diff_corpus
    )
    assert validate_quote_grounding(
        "\n+def compute_prompt_budget(max_context: int) -> int:\n+    return max_context - 4096\n",
        multi_file,
    )
    assert validate_quote_grounding("--- custom divider line", multi_file)
    assert validate_quote_grounding("index = first..second", multi_file)
    assert normalize_quote_line("+--- custom divider line", is_diff_body=True) == (
        "--- custom divider line"
    )
    assert normalize_quote_line("--- custom divider line", is_diff_body=False) == (
        "--- custom divider line"
    )
    _assert_diff_header_classification(multi_file)
    _assert_quote_grounding_boundaries(multi_file)


def _assert_provider_reasoning_telemetry_only(tmp_path: Path) -> None:
    profile = OpenAICompatProfileConfig(
        base_url="http://127.0.0.1:8080/v1", model="qwen3", max_context=32_768
    )
    for alias in ("reasoning_content", "reasoning"):
        marker = f"TELEMETRY_MARKER_{alias}"
        chat_resp = {
            "choices": [
                {
                    "message": {
                        "content": '{"items":[{"id":"INV-1"}],"reasoning":"authored"}',
                        alias: marker,
                    },
                    "finish_reason": "stop",
                }
            ]
        }
        with OpenAICompatBackend(
            profile,
            transport=httpx.MockTransport(lambda _r, b=chat_resp: httpx.Response(200, json=b)),
            sleep=lambda _s: None,
        ) as backend:
            client = BatchModelClient(backend=backend, system_prompt="sys")
            rec = client.call_json(
                phase="stage2a_invariants", slice_label=alias, user_prompt="items"
            )
        assert rec.reasoning_text == "authored" and rec.reasoning_chars == len(marker)
        assert marker not in rec.reasoning_text
        tel_draft, tel_prov = HandoffDraft(), ProvenanceLedger()
        register_emitted(
            tel_draft,
            tel_prov,
            EmittedBatch(history_rows=[{"subject": "INV-1", "disposition": "no_impact"}]),
            CallOrigin(rec.call_id, rec.phase, rec.prompt_sha256, rec.reasoning_text),
        )
        assert tel_prov.items[0].model_reasoning == "authored"
        sub_out = tmp_path / f"tel_{alias}"
        sub_out.mkdir()
        h_path = sub_out / "handoff.json"
        write_strict_handoff(h_path, tel_draft, tel_prov, {rec.call_id})
        ckpt = build_post_mqc_checkpoint(
            CheckpointBuildInputs(
                round_num=1,
                run_id=f"run-{alias}",
                contract_path=tmp_path / "contract.md",
                code_root=tmp_path,
                memory_root=tmp_path,
                stage0=Stage0State("L108", "leaf.json", "abc", {}, {}, {}, [], {}),
                stage1=Stage1Result(),
                stage2=Stage2Result(),
                draft=tel_draft,
                provenance=tel_prov,
                logged_call_ids=[rec.call_id],
                code_tree_id="code-tree",
                memory_tree_id="mem-tree",
            )
        )
        ckpt_path = write_post_mqc_checkpoint(sub_out, ckpt)
        assert marker not in h_path.read_text(encoding="utf-8")
        assert marker not in ckpt_path.read_text(encoding="utf-8")
        assert '"authored"' in ckpt_path.read_text(encoding="utf-8")


def _assert_scoped_remove_history_authorization(
    draft: HandoffDraft, prov: ProvenanceLedger
) -> None:
    draft.upsert_history({"subject": "onboarding:a.py", "disposition": "changed", "reason": "r1"})
    prov.snapshot_baseline_dispositions(draft.to_strict_dict())
    r_rm = apply_repair_patch(
        draft,
        {"remove_history_subjects": ["INV-1"]},
        prov,
        CallOrigin("call-0003", "stage3_writer_repair", "sha2"),
    )
    assert not r_rm.applied
    assert any("unauthorized remove_history_subjects" in e for e in r_rm.schema_errors)

    sc = PatchScope(frozenset(), frozenset({"onboarding:a.py", "INV-1"}))
    r_inv_rm = apply_scoped_repair_patch(
        draft,
        {"remove_history_subjects": ["INV-1"]},
        prov,
        CallOrigin("call-0003b", "stage3_mqc_repair", "sha2b"),
        sc,
    )
    assert not r_inv_rm.applied
    assert any("unauthorized remove_history_subjects" in e for e in r_inv_rm.schema_errors)
    r_out_rm = apply_scoped_repair_patch(
        draft,
        {"remove_history_subjects": ["onboarding:outside.py"]},
        prov,
        CallOrigin("call-0003c", "stage3_mqc_repair", "sha2c"),
        sc,
    )
    assert not r_out_rm.applied
    assert any("unauthorized remove_history_subjects" in e for e in r_out_rm.schema_errors)
    r_ok_rm = apply_scoped_repair_patch(
        draft,
        {"remove_history_subjects": ["onboarding:a.py"]},
        prov,
        CallOrigin("call-0003d", "stage3_mqc_repair", "sha2d"),
        sc,
    )
    assert r_ok_rm.applied
    assert all(h["subject"] != "onboarding:a.py" for h in draft.history)
    assert prov.disposition_flips[-1]["afterDisposition"] == "<removed>"
    draft.upsert_history({"subject": "onboarding:b.py", "disposition": "changed", "reason": "r1"})
    r_exp_rm = apply_repair_patch(
        draft,
        {"remove_history_subjects": ["onboarding:b.py"]},
        prov,
        CallOrigin("call-0003e", "stage3_writer_repair", "sha2e"),
        allowed_remove_history_subjects=frozenset({"onboarding:b.py"}),
    )
    assert r_exp_rm.applied
    assert all(h["subject"] != "onboarding:b.py" for h in draft.history)


def test_assembler_strict_handoff_namespacing_and_flip_ban(tmp_path: Path) -> None:
    # Typed identifier DTOs & LocalHandleAllocator collision-freedom / stability across retries.
    assert StoredId(id="INV-123456").prefix == "INV"
    assert ProposalRef(handle="s2a-0001").as_handoff_ref() == "handoff:s2a-0001"
    assert EvidenceRef.parse("code:src/a.py").render() == "code:src/a.py"
    alloc = LocalHandleAllocator(run_tag="s2a")
    ns_e, ns_r, ns_h, id_map = alloc.bind_item_handles(
        "inv:INV-1",
        entries=[{"id": "e1", "kind": "clause"}],
        records=[{"key": "r1", "kind": "family", "fields": {"members": ["handoff:e1"]}}],
        history_rows=[
            {"subject": "INV-1", "disposition": "extended", "covers": [{"handoff": "e1"}]}
        ],
    )
    assert id_map["e1"] == "s2a-0001"
    assert ns_e[0]["id"] == "s2a-0001"
    assert ns_r[0]["fields"]["members"] == ["handoff:s2a-0001"]
    assert ns_h[0]["covers"][0]["handoff"] == "s2a-0001"
    # Same logical key stays stable across retry; distinct scope gets fresh handle without collision.
    assert alloc.allocate("inv:INV-1::entry::e1").handle == "s2a-0001"
    assert alloc.allocate("inv:INV-2::entry::e1").handle == "s2a-0003"
    # Two independent stored records using identical local key 'fam' BOTH survive.
    rec_draft = HandoffDraft()
    for fam_id in ("FAM-111111", "FAM-222222"):
        _, bound_r, _, _ = alloc.bind_item_handles(
            fam_id, [], [{"key": "fam", "id": fam_id, "kind": "family"}], []
        )
        rec_draft.upsert_record(bound_r[0])
    assert [r["id"] for r in rec_draft.records] == ["FAM-111111", "FAM-222222"]
    # Duplicate raw entry ID in same call is rejected; invalid StoredId is rejected.
    with pytest.raises(ValueError, match="duplicate raw entry id"):
        alloc.bind_item_handles("dup", [{"id": "e1"}, {"id": "e1"}], [], [])
    with pytest.raises(ValueError, match="invalid StoredId"):
        alloc.bind_item_handles("bad-id", [], [{"id": "not-a-valid-id", "kind": "family"}], [])
    # Restored Stage 3 allocator continues counter from draft + persisted state without restarting.
    resumed = LocalHandleAllocator.from_draft(rec_draft, run_tag="s2a", state=alloc.to_state())
    next_h = resumed.allocate("r2:new").handle
    assert next_h not in {"s2a-0001", "s2a-0002", "s2a-0003", "s2a-0004"}
    assert next_h == "s2a-0005"

    # Bounded <=24k Tier-1/Tier-2 candidate brief cap on large catalog.
    big_cat = [
        {
            "id": f"INV-{i:06d}",
            "title": f"Rule {i}",
            "statement": ("Detail sentence for catalog item " * 12) + str(i),
            "paths": ["src/touched.py"] if i == 0 else [f"other/mod_{i}.py"],
        }
        for i in range(250)
    ]
    briefs = build_invariant_candidate_briefs(
        big_cat, touched_files=["src/touched.py"], flagged_ids=["INV-000000"]
    )
    assert briefs[0]["id"] == "INV-000000" and briefs[0]["tier"] == 1
    assert briefs[-1].get("_truncated") is True and briefs[-1]["omitted_count"] > 0
    assert len(json.dumps(briefs, separators=(",", ":")).encode()) <= MAX_CANDIDATE_BRIEF_CHARS

    draft = HandoffDraft()
    prov = ProvenanceLedger()
    register_emitted(
        draft,
        prov,
        EmittedBatch(
            entries=[
                {"id": "e2", "kind": "clause", "invariant_id": "INV-1", "source_call_id": "x"}
            ],
            history_rows=[{"subject": "INV-1", "disposition": "changed", "because": ["DEC-1"]}],
        ),
        CallOrigin("call-0002", "stage2a_invariants", "sha"),
    )
    prov.snapshot_baseline_dispositions(draft.to_strict_dict())
    # Unauthorized remove_history_subjects is still blocked cleanly by scope authorization.
    _assert_scoped_remove_history_authorization(draft, prov)

    # Authorized disposition update applies cleanly without semantic flip-ban veto & logs telemetry.
    r_upd = apply_repair_patch(
        draft,
        {
            "upsert_history": [
                {"subject": "INV-1", "disposition": "no_impact", "because": ["DEC-1"]}
            ]
        },
        prov,
        CallOrigin("call-0004", "stage3_writer_repair", "sha3"),
    )
    assert r_upd.applied
    assert prov.disposition_flips and prov.disposition_flips[-1]["afterDisposition"] == "no_impact"

    # Strict 3-key handoff output strips metadata.
    draft.upsert_history({"subject": "INV-1", "disposition": "changed", "because": ["DEC-1"]})
    handoff_path = tmp_path / "handoff.json"
    handoff = write_strict_handoff(
        handoff_path, draft, prov, {"call-0002", "call-0003", "call-0004"}
    )
    assert set(handoff) == {"entries", "records", "history"}
    assert "source_call_id" not in handoff["entries"][0]
    assert handoff["history"][0]["because"] == ["DEC-1"]
    _assert_provider_reasoning_telemetry_only(tmp_path)


def test_alignments_keep_covers_and_family_routes(tmp_path: Path) -> None:
    # sanitize_keep_row respects `fields` keys as supplied.
    base = {
        "title": "T",
        "statement": "S",
        "conditions": ["c1"],
        "exclusions": ["e1"],
        "revision": 2,
    }
    sanitized = sanitize_keep_row(
        {
            "id": "INV-1",
            "kind": "invariant",
            "fields": {"conditions": ["c2"]},
            "keep": ["conditions", "exclusions"],
        },
        base,
        kind="invariant",
    )
    assert "conditions" not in sanitized["keep"]
    assert "exclusions" in sanitized["keep"]

    memory_root = tmp_path / "memory"
    fam_dir = memory_root / "knowledge" / "families"
    fam_dir.mkdir(parents=True)
    (fam_dir / "FAM-001.json").write_text(
        json.dumps(
            {
                "id": "FAM-001",
                "title": "F",
                "guarantee": "G",
                "members": ["INV-1"],
                "routes": ["src/oldpkg"],
            }
        ),
        encoding="utf-8",
    )

    draft = HandoffDraft(
        entries=[
            {
                "id": "ent-1",
                "kind": "clause",
                "invariant_id": "INV-1",
                "keep": ["statement"],
                "target": [{"path": "src/newpkg/a.py"}],
            }
        ],
        records=[
            {
                "id": "FAM-001",
                "kind": "family",
                "fields": {"members": ["handoff:ent-1"]},
            }
        ],
        history=[
            {"subject": "INV-1", "disposition": "moved", "reason": "shifted"},
            {"subject": "FAM-001", "disposition": "no_impact", "examined": [{"id": "INV-1"}]},
            {"subject": "hunk:src/newpkg/a.py:1", "disposition": "no_invariant", "reason": "ok"},
        ],
    )
    prov = ProvenanceLedger()
    assert len(sync_attached_invariant_covers(draft, prov)) == 1
    assert {"handoff": "ent-1"} in draft.history[0]["covers"]

    events = sync_family_member_routes(draft, memory_root=memory_root, provenance=prov)
    assert any(ev["kind"] == "sync_family_routes" for ev in events)
    assert draft.history[1]["examined"] == ["INV-1"]
    assert draft.history[1]["disposition"] == "rerouted"

    draft.upsert_history({"subject": "INV-UNMOVED", "disposition": "moved", "reason": "shifted"})
    assert align_unreanchored_moved_rows(
        draft,
        [{"where": "history[4]", "message": f"-: Value error, {MOVED_REANCHOR_REQUIREMENT}"}],
        prov,
    ) == ["INV-UNMOVED"]
    assert any(
        h["subject"] == "INV-UNMOVED" and h["disposition"] == "no_impact" for h in draft.history
    )

    dep = sanitize_dependent_record(
        {"fields": {"confirmed": {}, "stands_on_patch": {"keep_unchanged": True, "add": []}}},
        "DPD-1",
        "docs/a.md",
        leaf_id="261210-GCP-L3",
        unresolvable_links=[{"kind": "record", "id": "INV-OLD"}],
    )
    assert dep["fields"]["confirmed"]["task"] == "261210-GCP-L3"
    assert {"kind": "record", "id": "INV-OLD"} in dep["fields"]["stands_on_patch"]["remove"]

    dropped = cleanup_superseded_same_file_hunks(
        draft,
        {
            "validationProblems": [
                {"target_id": "hunk:src/newpkg/a.py:1", "message": "already covered"}
            ]
        },
        {"ent-1"},
        prov,
    )
    assert dropped == ["hunk:src/newpkg/a.py:1"]


def test_ar_bridge_structured_mqc_extraction_no_markdown_scraping(tmp_path: Path) -> None:
    wl_path = tmp_path / "worklist.json"
    wl_path.write_text(
        json.dumps(
            {
                "items": [
                    {"kind": "touched_invariant", "subject": "INV-9", "reason": "open"},
                    {"kind": "touched_invariant", "subject": "INV-DONE", "satisfiedBy": "row-1"},
                ]
            }
        ),
        encoding="utf-8",
    )
    mqc = {
        "repairFindings": [
            {
                "check": "citations",
                "document": "onboarding/a.md",
                "code": "R1",
                "reason": "stale...",
            }
        ],
        "missingOnboardingRows": [{"document": "onboarding/b.md", "reason": "missing"}],
        "staleRouteIndexes": ["onboarding/INDEX.md"],
        "knowledgeWorklist": {"path": str(wl_path)},
    }
    findings = extract_structured_mqc_findings(mqc)
    assert len(findings) == 4
    assert findings[0]["openWorklistItems"][0]["subject"] == "INV-9"
    assert any(
        f.get("check") == "knowledge-worklist" and f.get("subject") == "INV-9" for f in findings
    )
    assert all(x["subject"] != "INV-DONE" for x in findings[0]["openWorklistItems"])


def test_stage0_registry_kinds_shared_prefix_and_test_scanners(tmp_path: Path) -> None:
    verify_registry_kinds()
    validate_bundle_worklist_kinds(
        {"obligations": {"worklistItems": [{"kind": "touched_invariant", "subject": "INV-1"}]}}
    )
    with pytest.raises(HarnessAbort) as exc:
        validate_bundle_worklist_kinds(
            {"obligations": {"worklistItems": [{"kind": "brand_new_unmapped_kind"}]}}
        )
    assert exc.value.stop_reason is StopReason.UNMAPPED_WORKLIST_KIND

    # Shared prefix attaches ALL verbatim diffs when room remains, or returns empty (never truncates).
    prefix, files, has_tests = build_shared_prefix_if_fits(
        SharedPrefixInputs(
            leaf_id="L3",
            task_doc_rel="leaf.json",
            changed_files=["src/a.py"],
            file_diffs={"src/a.py": "+def f():\n+    return 1\n"},
            verified_tests={"tests/test_a.py": ["tests/test_a.py::test_f"]},
            system_prompt="sys",
            prompt_budget=64_000,
        )
    )
    assert "+def f():" in prefix and files == frozenset({"src/a.py"}) and has_tests

    empty_prefix, empty_files, _ = build_shared_prefix_if_fits(
        SharedPrefixInputs(
            leaf_id="L3",
            task_doc_rel="leaf.json",
            changed_files=["src/big.py"],
            file_diffs={"src/big.py": "+x = 1\n" * 5_000},
            verified_tests={},
            system_prompt="sys",
            prompt_budget=8_192,
        )
    )
    assert empty_prefix == "" and empty_files == frozenset()

    # Python AST + TS/JS test scanning.
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_py.py").write_text(
        "import unittest\n\ndef test_top():\n    pass\n\n"
        "class _Base(unittest.TestCase):\n    def test_skip(self):\n        pass\n\n"
        "class TestSuite:\n    def test_inner(self):\n        pass\n\n"
        "class RangeTests(unittest.TestCase):\n    def test_range(self):\n        pass\n\n"
        "class SubRange(_Base):\n    def test_sub(self):\n        pass\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "app.test.ts").write_text(
        'describe("Outer", () => {\n  it("handles ok", () => {});\n  it.each([1])("row %d", () => {});\n});\n',
        encoding="utf-8",
    )
    scanned = scan_test_files(tmp_path, ["tests/test_py.py", "tests/app.test.ts"])
    assert [c.nodeid for c in scanned["tests/test_py.py"]] == [
        "tests/test_py.py::test_top",
        "tests/test_py.py::TestSuite::test_inner",
        "tests/test_py.py::RangeTests::test_range",
        "tests/test_py.py::SubRange::test_sub",
    ]
    assert [c.nodeid for c in scanned["tests/app.test.ts"]] == [
        "tests/app.test.ts::Outer > handles ok",
        "tests/app.test.ts::lines 3-3",
    ]


def test_orchestrator_end_to_end_and_always_flush_provenance_on_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_cfg(tmp_path)
    candidates_file = tmp_path / "empty_cands.json"
    candidates_file.write_text(json.dumps({"candidates": []}), encoding="utf-8")

    stub_bridge = _StubBridge(
        memory_root=cfg.memory_root,
        code_root=cfg.code_root,
        coherence_replies=[
            {
                "ok": True,
                "state": "prepared",
                "preparedBindingDigest": "bind-ok",
                "candidatesPath": str(candidates_file),
            },
            {"ok": True, "state": "published"},
            {"ok": True, "state": "valid", "closeoutReady": True},
        ],
    )
    monkeypatch.setattr(
        "agents_remember.application.curation_pipeline.orchestrator.InProcessARBridge",
        lambda _cfg: stub_bridge,
    )
    monkeypatch.setattr(
        "agents_remember.application.curation_pipeline.stage0.prep.capture_file_diffs",
        lambda _root, _base: ([], {}),
    )
    monkeypatch.setattr(
        "agents_remember.application.curation_pipeline.stage0.prep.leaf_document_ref",
        lambda _contract: "leaf.json",
    )
    backend = _ScriptedBackend(replies=[])
    result = run_curation_pipeline(cfg, backend=backend)
    assert result.ok and result.stop_reason == "completed" and backend.closed
    prov_doc = json.loads((cfg.out_dir / "run_provenance.json").read_text(encoding="utf-8"))
    assert prov_doc["contractSha256"] == contract_sha256()
    assert prov_doc["profileFingerprint"]["kind"] == "scripted"
    assert (cfg.out_dir / "llm_calls.jsonl").is_file()

    # Abort path still closes backend and flushes run_provenance.json + llm_calls.jsonl.
    abort_cfg = _make_cfg(tmp_path / "abort_case")
    obs = {"worklistItems": [{"kind": "unknown_kind_xyz"}]}
    abort_b = {"state": "complete", "obligations": obs}
    abort_bridge = _StubBridge(abort_cfg.memory_root, abort_cfg.code_root, bundle=abort_b)
    monkeypatch.setattr(
        "agents_remember.application.curation_pipeline.orchestrator.InProcessARBridge",
        lambda _cfg: abort_bridge,
    )
    abort_backend = _ScriptedBackend(replies=[])
    abort_res = run_curation_pipeline(abort_cfg, backend=abort_backend)
    assert not abort_res.ok and abort_res.stop_reason == "gate_failed"
    assert abort_res.phases["stop"]["reason"] == "unmapped_worklist_kind"
    assert abort_backend.closed
    abort_prov = json.loads((abort_cfg.out_dir / "run_provenance.json").read_text(encoding="utf-8"))
    assert abort_prov["stopReason"] == "gate_failed"
    assert abort_prov["phases"]["stop"]["reason"] == "unmapped_worklist_kind"
    assert abort_prov["profileFingerprint"]["kind"] == "scripted"


def _assert_bridge_and_card_edge_helpers(tmp_path: Path) -> Path:
    findings = extract_structured_mqc_findings(
        {"checks": {"links": {"findings": [{"document": "a.md", "reason": "broken"}]}}}
    )
    assert len(findings) == 1 and findings[0]["check"] == "links"
    norm = ar_bridge._normalize_citation_fix(
        {"ok": True, "authoring": {"refused": ["x.md"]}}, dry_run=False
    )
    assert norm["refused"] == ["x.md"]
    coord = tmp_path / "coord"
    task_file = coord / "tasks" / "agents-remember" / "task" / "03_leaf.json"
    task_file.parent.mkdir(parents=True)
    task_file.write_text(json.dumps({"id": "261210-GCP-L3"}), encoding="utf-8")
    fake_contract = type(
        "_C",
        (),
        {
            "coordination_root": coord,
            "repo_name": "agents-remember",
            "task_root": task_file.parent,
            "leaf_id": "261210-GCP-L3",
            "leaf_slug": "03_leaf",
        },
    )()
    assert ar_bridge.leaf_document_ref(cast(Any, fake_contract)) == "task/03_leaf.json"

    lifted, moved = relocate_overview_r80_7_citations(
        "# Overview\n\n## Tail\n\n- Citation [1]\n\nTrailing prose breaking citations.\n"
    )
    assert moved >= 1 and not check_overview_citations_at_end(lifted)

    mem = tmp_path / "mem"
    sc = mem / "onboarding" / "src" / "a.py.json"
    sc.parent.mkdir(parents=True)
    sc.write_text(json.dumps({"references": {"1": {"locator": "fn"}}}), encoding="utf-8")
    assert stage1_cards._load_sidecar_refs(mem, "onboarding/src/a.py.md", ["1"]) == {
        "1": {"locator": "fn"}
    }
    big_sc = mem / "onboarding" / "src" / "big.py.json"
    big_sc.write_text(
        json.dumps({"references": {str(i): {"locator": "fn"} for i in range(1, 30)}}),
        encoding="utf-8",
    )
    assert stage1_cards._load_sidecar_refs(mem, "onboarding/src/big.py.md", []) == {}
    assert set(stage1_cards._load_sidecar_refs(mem, "onboarding/src/big.py.md", ["2"])) == {"2"}
    return mem


def _assert_stage0_stage2_and_alignment_edge_helpers(
    tmp_path: Path, mem: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "code").mkdir()
    (tmp_path / "code" / "new.py").write_text("a = 1\n", encoding="utf-8")
    outputs = iter([b"tracked.py\0", b"new.py\0", b"+diff line\n"])
    monkeypatch.setattr(
        stage0_prep._d,
        "git_run",
        lambda *_a, **_kw: type(
            "_P", (), {"returncode": 0, "stderr": b"", "stdout": next(outputs)}
        )(),
    )
    changed, diffs = stage0_prep.capture_file_diffs(tmp_path / "code", "abc123")
    assert changed == ["new.py", "tracked.py"] and "new.py" in diffs and "tracked.py" in diffs
    ov_path = mem / "onboarding" / "overview.md"
    ov_path.write_text("# Ov\n\n## A\n\n- Note [1]\n\n## B\n\nText.\n", encoding="utf-8")
    reloc = stage0_prep._relocate_bundle_overviews(
        mem,
        {
            "obligations": {
                "referenceAnchors": {"bySidecar": [{"document": "overview.md"}]},
                "worklistItems": [
                    {
                        "kind": "onboarding_trace",
                        "facts": {"cardPath": "onboarding/overview.md"},
                    }
                ],
            },
        },
    )
    assert reloc == ["onboarding/overview.md"]

    cfg = _make_cfg(tmp_path / "s2collect")
    s0 = Stage0State("L3", "leaf.json", "abc", {}, {}, {}, [], {})
    bundle_mix = {
        "linkedItems": [
            {"invariantId": "INV-1", "worklistItemKind": "touched_invariant", "anchors": []}
        ],
        "obligations": {
            "worklistItems": [
                {"kind": "stale_invariant", "subject": "INV-2"},
                {"kind": "touched_invariant", "subject": "INV-1"},
            ]
        },
    }
    s2_in = Stage2Inputs(
        cfg, s0, bundle_mix, cast(Any, object()), HandoffDraft(), ProvenanceLedger()
    )
    raw_by_id, _ = stage2_knowledge._collect_invariant_rows(s2_in, Stage2Result())
    assert set(raw_by_id) == {"INV-1", "INV-2"}

    dep = sanitize_dependent_record(
        {"fields": {}},
        "DPD-2",
        "docs/b.md",
        leaf_id="L3",
        unresolvable_links=[
            {"kind": "record", "id": "INV-9"},
            {"kind": "anchor", "anchor": {"path": "a.py"}},
            {"kind": "file", "path": "docs/old.md"},
        ],
    )
    assert len(dep["fields"]["stands_on_patch"]["remove"]) == 3

    root_cfg = _make_cfg(tmp_path / "roots")
    merged = merge_strip_roots(
        type("_Client", (), {"strip_roots": ("/extra", str(root_cfg.memory_root))})(),
        root_cfg,
    )
    assert merged == (
        "/extra",
        str(root_cfg.memory_root),
        str(root_cfg.code_root),
        str(root_cfg.out_dir),
    )


def test_edge_helpers_bridge_card_editor_stage0_and_alignments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem = _assert_bridge_and_card_edge_helpers(tmp_path)
    _assert_stage0_stage2_and_alignment_edge_helpers(tmp_path, mem, monkeypatch)


def test_in_process_ar_bridge_write_and_coherence_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    coord = tmp_path / "coord"
    task_file = coord / "tasks" / "agents-remember" / "task" / "03_leaf.json"
    task_file.parent.mkdir(parents=True)
    task_file.write_text(json.dumps({"id": "261210-GCP-L3"}), encoding="utf-8")
    fake_contract = type(
        "_C",
        (),
        {
            "coordination_root": coord,
            "repo_name": "agents-remember",
            "task_root": task_file.parent,
            "leaf_id": "261210-GCP-L3",
            "leaf_slug": "03_leaf",
        },
    )()
    bridge_cfg = _make_cfg(tmp_path / "br")
    monkeypatch.setattr(ar_bridge, "load_config", lambda _p: object())
    monkeypatch.setattr(ar_bridge, "load_contract", lambda _p: fake_contract)
    monkeypatch.setattr(ar_bridge._kwr, "is_converted", lambda _p: True)
    real_bridge = InProcessARBridge(bridge_cfg)
    handoff_file = bridge_cfg.out_dir / "h.json"
    handoff_file.write_text(
        json.dumps({"entries": [], "records": [], "history": []}), encoding="utf-8"
    )
    monkeypatch.setattr(
        ar_bridge._kwr,
        "leaf_write_report",
        lambda *_a, **_kw: type(
            "_R", (), {"state": "written", "to_document": lambda self: {"state": "written"}}
        )(),
    )
    assert real_bridge.write_handoff(handoff_file, commit=True)["ok"] is True
    monkeypatch.setattr(ar_bridge._kwr, "leaf_write_report", lambda *_a, **_kw: "bad invocation")
    assert real_bridge.write_handoff(handoff_file, commit=False)["ok"] is False
    monkeypatch.setattr(
        ar_bridge._cc_tool, "curator_coherence_tool", lambda _rt, _req: {"ok": True}
    )
    assert (
        real_bridge.curator_coherence(
            {"action": "prepare", "contract_path": str(bridge_cfg.contract_path)}
        )["ok"]
        is True
    )
    assert (
        real_bridge.curator_coherence(
            {"action": "publish", "contract_path": str(bridge_cfg.contract_path)}
        )["ok"]
        is False
    )
    seen_scopes: list[tuple[str, ...] | None] = []

    def _fake_cf(_rt: Any, **kwargs: Any) -> dict[str, Any]:
        scope = kwargs["operation_scope"]
        seen_scopes.append(scope.documents)
        return {"ok": True, "authoring": {"refused": []}}

    monkeypatch.setattr(ar_bridge._mt, "citation_fix_tool", _fake_cf)
    cf_reply = real_bridge.citation_fix(documents=["onboarding/pkg/gate.py.md"], dry_run=True)
    assert cf_reply["ok"] is True and seen_scopes == [("pkg/gate.py.md",)]


def test_real_ar_bundle_parity_and_dry_run_citation_fix(tmp_path: Path) -> None:
    """Real AR build_for_request() -> Stage 0/1/2 collectors and real citation_fix dry_run."""
    code, mem, code_base, mem_base = _real_bundle_fixture(tmp_path)
    built, _meta = build_for_request(
        BundleRequest(
            code_repository=code,
            base=code_base,
            candidate=None,
            code_worktree=code,
            memory_repository=mem,
            memory_base=mem_base,
            memory_candidate="HEAD",
            owner="261210-GCP-L3",
        )
    )
    bundle = dict(built.document)
    assert bundle.get("state") == "complete", f"incomplete bundle: {bundle}"
    summary = bundle["summary"]

    # Stage 0: real worklist kinds & fail-closed git diff capture using real baseCommit.
    validate_bundle_worklist_kinds(bundle)
    changed_files, file_diffs = stage0_prep.capture_file_diffs(
        code, bundle["gitMeta"]["baseCommit"]
    )
    assert len(changed_files) == summary["changedFiles"] == 1
    assert "pkg/gate.py" in file_diffs

    # Stage 1: real referenceAnchors.bySidecar collector matches bundle summary.
    _, ref_by_card = stage1_cards.collect_stage1_targets(bundle)
    assert "onboarding/pkg/gate.py.md" in ref_by_card
    assert summary["judgmentReferenceAnchors"] >= 1
    assert (
        ref_by_card["onboarding/pkg/gate.py.md"]["judgmentCount"]
        == summary["judgmentReferenceAnchors"]
    )

    # Stage 2A: real linkedItems + anchors[].entryId collector matches summary.
    cfg_r = _make_cfg(tmp_path / "real_s2")
    s0_r = Stage0State("L3", "leaf.json", code_base, bundle, {}, file_diffs, changed_files, {})
    s2_in = Stage2Inputs(
        cfg_r, s0_r, bundle, cast(Any, object()), HandoffDraft(), ProvenanceLedger()
    )
    s2_res = Stage2Result()
    raw_invs, owned_invs = stage2_knowledge._collect_invariant_rows(s2_in, s2_res)
    expected_invs = summary["touchedInvariants"] + summary["staleInvariants"]
    assert len(raw_invs) == expected_invs == 1
    assert "INV-AAAAAA" in raw_invs
    assert owned_invs["INV-AAAAAA"] == frozenset({"RLZ-A00001"})

    # Stage 2B: real familyCatalog collector matches summary.
    wl_r = list(bundle["obligations"]["worklistItems"])
    fam_items = stage2_relations._collect_family_items(s2_in, s2_res, wl_r)
    reached = {it["id"] for it in fam_items if it["id"].startswith("FAM-")}
    assert len(reached) == summary["reachedFamilies"] == 1
    assert "FAM-AAAAAA" in reached

    # Real converted_citation_fix(dry_run=True) on onboarding-relative card path.
    rel_doc = "onboarding/pkg/gate.py.md".removeprefix("onboarding/")
    fix_reply = converted_citation_fix(mem, code, documents=[rel_doc], dry_run=True)
    assert fix_reply["ok"] is True
    assert fix_reply["authoring"]["refused"] == []
