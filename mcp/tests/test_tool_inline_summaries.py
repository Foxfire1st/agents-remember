"""Focused tests for bounded MCP inline summaries across citation, write, integrity, and quality."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agents_remember.application.citation_fix_answer import citation_fix_answer
from agents_remember.application.knowledge_integrity_answer import integrity_answer
from agents_remember.application.knowledge_write_answer import compact_write_answer, write_answer
from agents_remember.application.knowledge_writer.case_proof import CLASS_TEST_DETAIL
from agents_remember.application.memory_quality.answer import (
    project_quality_finding,
    quality_result_answer,
)
from agents_remember.application.memory_quality.controller import _answered_quality_response
from agents_remember.application.tool_answer_log import tool_call_context
from agents_remember.application.tool_response import complete_tool_response
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.models.tokens import count_response_tokens
from agents_remember.models.tools.knowledge_responses import KnowledgeWriteResponse
from agents_remember.models.tools.tool_answer import (
    TOOL_ANSWER_OVERFLOW_MAX_TOKENS,
    ShortFormLocation,
    bound_for,
    short_form,
)
from agents_remember.models.tools.tool_answer_short_fields import declared_short_fields


def _write_document(**overrides: Any) -> dict[str, Any]:
    groups = (
        ("records", "entries", "historyRows", "evidence", "carried", "requirementEndpoints"),
        ("problems", "violations", "notes", "written", "removed"),
    )
    return {
        "state": "refused",
        "owner": "260101-DEMO-L1",
        "memoryRoot": "/tmp/memory",
        "codeTree": "a" * 40,
        "authorization": "260101-DEMO-L1",
        "provisionalIds": True,
        "plannedBeforeRefusal": 0,
        **{key: [] for group in groups for key in group},
        **overrides,
    }


def test_citation_fix_answer_attaches_judgment_by_file_on_ok_and_failure() -> None:
    stale_rows: list[dict[str, Any]] = []
    for idx in range(15):
        sidecar = f"onboarding/mcp/src/agents_remember/pkg/module_{idx:02d}.py.json"
        ref_count = 10 if idx == 0 else 2
        for ref_num in range(1, ref_count + 1):
            stale_rows.append(
                {
                    "check": "reference-state",
                    "path": sidecar,
                    "field": f"references.{ref_num}.targets.0",
                    "target": f"mcp/src/agents_remember/pkg/module_{idx:02d}.py",
                    "state": "stale:content-changed",
                    "message": f"{sidecar}: references.{ref_num}.targets.0 is stale",
                }
            )

    ok_whole = {
        "ok": True,
        "status": "converted",
        "dryRun": False,
        "repoId": "agents-remember",
        "documentCount": 20,
        "rewrittenCount": 5,
        "staleCount": len(stale_rows),
        "unreadableCount": 0,
        "refusedCount": 0,
        "stale": stale_rows,
    }
    ok_answer = citation_fix_answer(ok_whole)
    assert ok_answer["ok"] is True
    assert ok_answer["judgmentFileCount"] == 15
    assert len(ok_answer["judgmentByFile"]) == 12
    assert ok_answer["judgmentByFileTruncated"] is True
    top_sidecar = "onboarding/mcp/src/agents_remember/pkg/module_00.py.json"
    assert ok_answer["judgmentByFile"][top_sidecar]["count"] == 10
    assert len(ok_answer["judgmentByFile"][top_sidecar]["refs"]) == 8
    assert ok_answer["judgmentByFile"][top_sidecar]["refsTruncated"] is True
    assert ok_answer["judgmentByFile"][top_sidecar]["reasons"] == ["stale:content-changed"]
    assert count_response_tokens(ok_answer) <= bound_for("citation_fix")

    # Clean run omits all judgmentByFile keys.
    clean_answer = citation_fix_answer({**ok_whole, "staleCount": 0, "stale": []})
    assert "judgmentByFile" not in clean_answer
    assert "judgmentFileCount" not in clean_answer
    assert "judgmentByFileTruncated" not in clean_answer

    # Failed run preserves stale[:10], refused card path, and 8-entry judgmentByFile.
    fail_whole = {
        **ok_whole,
        "ok": False,
        "refusedCount": 1,
        "authoring": {
            "refused": [{"card": "onboarding/app.py.md", "reason": "ambiguous citation table"}]
        },
    }
    fail_answer = citation_fix_answer(fail_whole)
    assert fail_answer["ok"] is False
    assert len(fail_answer["stale"]) == 10
    assert len(fail_answer["judgmentByFile"]) == 8
    assert fail_answer["judgmentFileCount"] == 15
    assert fail_answer["judgmentByFileTruncated"] is True
    assert fail_answer["refused"] == [
        {"card": "onboarding/app.py.md", "reason": "ambiguous citation table"}
    ]
    assert count_response_tokens(fail_answer) <= bound_for("citation_fix")


def test_knowledge_write_answer_groups_problems_caps_inline_and_validates_strict_model() -> None:
    problems = [
        {
            "where": f"entries[{idx}] (E{idx}).proofs[1]",
            "message": (
                f"not a test reference: 'tests/test_mod.py::Suite.test_{idx}'; "
                "write '<path>::<Class>::<method>' (use '::' for Python class methods) "
                + ("extra detail " * 16)
            ),
        }
        for idx in range(1, 201)
    ] + [
        {
            "where": f"history[{idx}]",
            "message": "disposition 'changed' requires a concrete reason",
        }
        for idx in range(1, 15)
    ]
    violations = [
        {
            "rule": f"R{idx % 3}",
            "path": f"knowledge/invariants/INV-{idx:04d}.json",
            "field": "statement",
            "message": "x" * 260,
        }
        for idx in range(12)
    ]
    notes = [f"note {idx}" for idx in range(7)]
    document = _write_document(problems=problems, violations=violations, notes=notes)
    whole = write_answer(document, "/tmp/report.json", None)
    # Full answer validates strict KnowledgeWriteResponse
    KnowledgeWriteResponse.model_validate(whole)
    assert whole["problemCount"] == 214
    assert whole["problemsByField"]["entries.proofs"]["count"] == 200
    assert whole["problemsByField"]["history"]["count"] == 14
    assert whole["violationsByRule"]["R0"]["count"] == 4

    compact = compact_write_answer(whole)
    assert len(compact["problems"]) == 3
    assert compact["problemCount"] == 214
    assert compact["problemsTruncated"] is True
    assert all(len(row["message"]) <= 120 for row in compact["problems"])
    assert len(compact["violations"]) == 3
    assert compact["violationCount"] == 12
    assert compact["violationsTruncated"] is True
    assert all(len(row["message"]) <= 120 for row in compact["violations"])
    assert len(compact["notes"]) == 3
    assert compact["notesTruncated"] is True
    assert any("See skill://" in note for note in compact["notes"])
    assert count_response_tokens(compact) <= bound_for("knowledge_write")


def test_knowledge_write_combined_8_problem_and_8_violation_groups_fits_budget() -> None:
    """Worst-case combined 8 problem groups + 8 violation groups stays inside 1500-token bound."""
    prose_p = (
        "not a test reference; use path::name, path::Class::method (not Class.method), "
        "{path, symbol}, or {path, locator: {kind: line_range, start, end}} across candidate files"
    )
    prose_v = (
        "anchor target symbol could not be resolved uniquely in the candidate code tree after "
        "refactoring; update the sidecar reference locator or re-confirm dependent confirmation"
    )
    problems = [
        {"where": f"entries[{i}].field_segment_{i % 8}.proofs[{i % 3}]", "message": prose_p}
        for i in range(64)
    ]
    violations = [
        {
            "rule": f"R22.{i % 8}-long-validation-rule-name",
            "path": f"knowledge/invariants/INV-{i:04d}-long-descriptive-slug-for-invariant.json",
            "field": "realizations.0.anchor.locator",
            "message": prose_v,
        }
        for i in range(64)
    ]
    document = _write_document(
        memoryRoot="/tmp/worktrees/agents-remember/01_demo-ar/memory-01_demo",
        problems=problems,
        violations=violations,
        notes=[
            f"note {i}: revised invariant has no title and should be checked before landing"
            for i in range(7)
        ],
    )
    whole = write_answer(
        document,
        "/tmp/worktrees/agents-remember/01_demo-ar/reports/handoff-report-1234567890abcdef.json",
        None,
    )
    KnowledgeWriteResponse.model_validate(whole)
    compact = compact_write_answer(whole)
    assert len(compact["problemsByField"]) == 8
    assert len(compact["violationsByRule"]) == 8
    assert any("See skill://" in note for note in compact["notes"])
    assert count_response_tokens(compact) <= bound_for("knowledge_write")


def test_knowledge_integrity_answer_enriches_by_rule_and_compacts_violations_without_mutating() -> (
    None
):
    long_violations = [
        {
            "path": f"onboarding/mcp/src/agents_remember/mod_{idx % 12:02d}.py.json",
            "field": f"references.{idx % 5 + 1}.targets.0",
            "rule": "R198.1-reference-anchor" if idx < 100 else "R04-anchor-current",
            "reportOnly": idx < 100,
            "message": (
                f"onboarding/mcp/src/agents_remember/mod_{idx % 12:02d}.py.json: "
                f"references.{idx % 5 + 1}.targets.0: reference target stale because "
                "anchor content changed across multiple lines " + ("context " * 20)
            ),
        }
        for idx in range(116)
    ]
    whole = {
        "ok": True,
        "operation": "knowledge_integrity_check",
        "state": "reported",
        "memoryRoot": "/tmp/memory",
        "codeRoot": "/tmp/code",
        "bases": ["b" * 40],
        "validation": {
            "candidate": "/tmp/memory",
            "ok": False,
            "refusalCount": 16,
            "reportCount": 100,
            "byRule": [
                {"rule": "R198.1-reference-anchor", "reportOnly": True, "count": 100},
                {"rule": "R04-anchor-current", "reportOnly": False, "count": 16},
            ],
            "violations": long_violations,
            "violationsTruncated": True,
        },
    }
    first_original_msg = whole["validation"]["violations"][0]["message"]
    shaped = integrity_answer(whole)
    # Whole result is untouched (lossless for logging)
    assert whole["validation"]["violations"][0]["message"] == first_original_msg
    assert "pathCount" not in whole["validation"]["byRule"][0]

    val = shaped["validation"]
    assert val["ruleCount"] == 2
    assert "byRuleTruncated" not in val
    # Refusing rule sorted ahead of report-only rule
    assert val["byRule"][0]["rule"] == "R04-anchor-current"
    assert val["byRule"][0]["reportOnly"] is False
    assert val["byRule"][0]["pathCount"] >= 1
    assert len(val["byRule"][0]["paths"]) <= 2
    assert val["byRule"][1]["rule"] == "R198.1-reference-anchor"
    assert val["byRule"][1]["pathCount"] == 12
    assert len(val["byRule"][1]["paths"]) == 2
    assert val["violations"]["count"] == 116
    assert len(val["violations"]["items"]) == 10
    assert val["violations"]["truncated"] is True
    for item in val["violations"]["items"]:
        assert len(item["message"]) <= 140
        assert not item["message"].startswith(f"{item['path']}: ")
    assert count_response_tokens(shaped) <= bound_for("knowledge_integrity_check")


def test_memory_quality_answer_maps_validator_rule_and_summarizes_full_blocking_population() -> (
    None
):
    validator_finding = {
        "check": "knowledge-validator",
        "rule": "R04-anchor-current",
        "path": "onboarding/app.py.json",
        "message": "anchor target moved " + ("word " * 50),
    }
    projected = project_quality_finding(validator_finding)
    assert projected["code"] == "R04-anchor-current"

    repair_findings = (
        [
            {
                "check": "reference-state",
                "rule": "R198.1-reference-anchor",
                "path": f"onboarding/f{idx % 10}.py.json",
                "message": "stale reference anchor " + ("detail " * 35),
            }
            for idx in range(250)
        ]
        + [
            {
                "check": "knowledge-gate",
                "code": "worklist-open",
                "path": f"knowledge/invariants/INV-{idx}.json",
                "message": "unanswered touched invariant",
            }
            for idx in range(15)
        ]
        + [
            {
                "check": "deferrals",
                "code": "DFR-due",
                "path": "knowledge/dependents/DPD-1.json",
                "message": "deferral condition triggered",
            }
            for _ in range(6)
        ]
    )
    whole = {
        "ok": False,
        "repoId": "agents-remember",
        "onboardingRoot": "/tmp/memory/onboarding",
        "checklistStatus": "action-required",
        "qualityChecklistStatus": "action-required",
        "closeoutReady": False,
        "curatorActionableCount": len(repair_findings),
        "memoryRepairCount": len(repair_findings),
        "repairFindings": repair_findings,
        "reportPath": "/tmp/reports/checklist.md",
    }
    answer = quality_result_answer(whole)
    assert answer["blockingCount"] == 271
    assert len(answer["blocking"]) == 10
    assert all(len(row["reason"]) <= 140 for row in answer["blocking"])
    assert answer["blocking"][0]["code"] == "R198.1-reference-anchor"
    # blockingByRule sees ALL 3 groups even though blocking[:10] only held R198.1!
    codes = {group["code"]: group for group in answer["blockingByRule"]}
    assert set(codes) == {"R198.1-reference-anchor", "worklist-open", "DFR-due"}
    assert codes["R198.1-reference-anchor"]["count"] == 250
    assert codes["R198.1-reference-anchor"]["pathCount"] == 10
    assert len(codes["R198.1-reference-anchor"]["paths"]) == 2
    assert codes["worklist-open"]["count"] == 15
    assert codes["DFR-due"]["count"] == 6
    assert "blockingByRuleTruncated" not in answer
    assert count_response_tokens(answer) <= bound_for("memory_quality_check")

    # Clean run omits blockingByRule
    clean = quality_result_answer({"ok": True, "repoId": "agents-remember"})
    assert "blockingByRule" not in clean
    assert "blockingByRuleTruncated" not in clean

    # Clean full-checklist run with non-blocking findings must NOT leak findings into blocking
    clean_checklist = quality_result_answer(
        {
            "ok": True,
            "repoId": "agents-remember",
            "qualityChecklistStatus": "ready-for-closeout",
            "curatorActionableCount": 0,
            "repairFindings": [],
            "missingOnboardingRows": [],
            "staleRouteIndexes": [],
            "findings": [
                {
                    "check": "git-guard",
                    "code": "commit-owned-info",
                    "path": "onboarding/a.py.json",
                    "message": "pre-commit note excluded from curator blockers",
                }
            ],
        }
    )
    assert clean_checklist["blockingCount"] == 0
    assert "blocking" not in clean_checklist
    assert "blockingByRule" not in clean_checklist


def test_truncation_flags_and_defensive_type_guards() -> None:
    # >8 problem fields and >8 violation rules set *Truncated flags
    many_problems = [{"where": f"field_{i}[0]", "message": f"bad {i}"} for i in range(10)]
    many_violations = [
        {"rule": f"R{i:02d}", "path": f"p{i}.json", "message": f"viol {i}"} for i in range(10)
    ]
    raw_write = {
        "state": "refused",
        "problems": many_problems,
        "violations": many_violations,
        "problemCount": True,
        "violationCount": False,
    }
    compact_w = compact_write_answer(raw_write)
    assert compact_w["problemsByFieldTruncated"] is True
    assert compact_w["violationsByRuleTruncated"] is True
    assert compact_w["problemCount"] == 10
    assert compact_w["violationCount"] == 10

    # >8 integrity rules and violations["count"] = None do not raise TypeError
    many_kic = {
        "ok": False,
        "validation": {
            "ok": False,
            "byRule": [
                {"rule": f"R{i:02d}", "severity": "refusing", "count": 1} for i in range(10)
            ],
            "violations": {
                "count": None,
                "items": [
                    {
                        "rule": f"R{i:02d}",
                        "severity": "refusing",
                        "path": f"a{i}.json",
                        "message": "m",
                    }
                    for i in range(10)
                ],
            },
        },
    }
    shaped_kic = integrity_answer(many_kic)
    assert shaped_kic["validation"]["byRuleTruncated"] is True

    # >8 blocking rules in MQC sets blockingByRuleTruncated
    many_mqc = quality_result_answer(
        {
            "ok": False,
            "curatorActionableCount": 10,
            "repairFindings": [
                {"check": "kv", "rule": f"R{i:02d}", "path": f"a{i}.json", "message": "m"}
                for i in range(10)
            ],
        }
    )
    assert many_mqc["blockingByRuleTruncated"] is True


def test_memory_quality_inline_gate_and_worklist_summaries_fit_bound() -> None:
    gate = {
        "state": "pass",
        "openItemCount": 0,
        "violationCount": 0,
        "findingCount": 0,
        "reportOnlyCount": 3,
    }
    worklist = {"state": "complete", "itemCount": 14, "incomplete": []}
    ok_answer = quality_result_answer(
        {
            "ok": True,
            "repoId": "agents-remember",
            "knowledgeGate": gate,
            "knowledgeWorklist": worklist,
        }
    )
    assert ok_answer["knowledgeGateSummary"] == {
        "state": "pass",
        "openItemCount": 0,
        "violationCount": 0,
        "findingCount": 0,
    }
    assert ok_answer["knowledgeWorklistSummary"] == {"state": "complete", "itemCount": 14}
    assert "knowledgeGate" not in ok_answer
    assert "knowledgeWorklist" not in ok_answer

    # Failing 8-rule deep-path worst case stays <= 1500 tokens and surfaces incompleteCount.
    deep_findings = [
        {
            "check": "knowledge-validator",
            "rule": f"R22.{idx}-deep-validation-rule-check",
            "path": (
                f"onboarding/mcp/src/agents_remember/application/subpkg_{idx}/"
                f"very_long_module_name_for_path_budget_{idx:02d}.py.json"
            ),
            "place": f"mcp/src/agents_remember/application/subpkg_{idx}/module_{idx:02d}.py",
            "message": (
                "anchor target symbol could not be resolved uniquely in candidate code tree "
                "after refactoring and requires explicit re-authoring before closeout"
            ),
        }
        for idx in range(16)
    ]
    fail_answer = quality_result_answer(
        {
            "ok": False,
            "repoId": "agents-remember",
            "onboardingRoot": (
                "/tmp/worktrees/agents-remember/01_very-long-leaf-name-for-budget/"
                "memory-01_very-long-leaf-name-for-budget/onboarding"
            ),
            "checklistStatus": "action-required",
            "qualityChecklistStatus": "action-required",
            "closeoutReady": False,
            "curatorActionableCount": len(deep_findings),
            "memoryRepairCount": len(deep_findings),
            "repairFindings": deep_findings,
            "reportPath": "/tmp/enclosure/reports/curator-memory-quality.md",
            "attestationPath": "/tmp/enclosure/reports/curator-memory-quality.json",
            "knowledgeGate": {
                "state": "refused",
                "openItemCount": 4,
                "violationCount": 12,
                "findingCount": 16,
            },
            "knowledgeWorklist": {
                "state": "incomplete",
                "itemCount": 19,
                "incomplete": [{"input": "K_C", "detail": "unreadable"}],
            },
        }
    )
    assert fail_answer["knowledgeGateSummary"] == {
        "state": "refused",
        "openItemCount": 4,
        "violationCount": 12,
        "findingCount": 16,
    }
    assert fail_answer["knowledgeWorklistSummary"] == {
        "state": "incomplete",
        "itemCount": 19,
        "incompleteCount": 1,
    }
    assert all(len(row["reason"]) <= 40 for row in fail_answer["blocking"])
    delivered_fail = {
        **fail_answer,
        "log": "/tmp/worktrees/agents-remember/01_demo-ar/logs/ar-tools-2026-12-04/100332-memory_quality_check-ab12.json",
    }
    assert count_response_tokens(delivered_fail) <= bound_for("memory_quality_check")


def test_knowledge_write_unclipped_refusal_records_and_evidence_summaries_fit_bound() -> None:
    # Single-side problem refusal preserves up to 220 chars inline and in problemsByField.
    msg_195 = (
        "records[1].fields.stands_on[0]: expected flat {'kind': 'file', 'path': '...'} or "
        "{'kind': 'record', 'id': 'INV-...'} shape, not nested stored-record sub-objects; "
        "omit writer-owned blob/content."
    )
    assert 120 < len(msg_195) <= 220
    single_doc = _write_document(
        problems=[
            {"where": f"records[{i}].fields.stands_on[0]", "message": msg_195} for i in range(1, 9)
        ],
    )
    refused_whole = write_answer(single_doc, "/tmp/report.json", None)
    KnowledgeWriteResponse.model_validate(refused_whole)
    refused_compact = compact_write_answer(refused_whole)
    assert refused_compact["problems"][0]["message"] == msg_195
    assert (
        refused_compact["problemsByField"]["records.fields.stands_on"]["sampleMessage"] == msg_195
    )
    assert "recordsSummary" not in refused_compact
    assert "evidenceSummary" not in refused_compact
    assert count_response_tokens(refused_compact) <= bound_for("knowledge_write")

    # Written run carries recordsSummary (capped at 15) + evidenceSummary (missingSamples capped at 5)
    # alongside 8 report-only violations (realistic ~93-char onboarding paths), 3 140-char notes,
    # and the delivered ~100-char log path — tightening violation messages to <= 120c so the
    # delivered payload stays strictly <= 1500 tokens without tripping short-form overflow.
    written_doc = {
        **single_doc,
        "state": "written",
        "provisionalIds": False,
        "problems": [],
        "records": [
            {"id": f"INV-AAA{i:03d}", "kind": "failure_mode", "action": "updated", "revision": i}
            for i in range(1, 19)
        ],
        "evidence": [
            {
                "entry": "INV-AAA001",
                "evidence": ["tests/test_a.py::test_ok"],
                "storedIn": ["knowledge/invariants/INV-AAA001.json"],
                "tests": [
                    {"test": "tests/test_a.py::test_ok", "state": "proof_written", "detail": None},
                    *[
                        {
                            "test": f"mcp/tests/test_missing_suite_{i}.py::Suite::test_behavior_case_{i}",
                            "state": "needs_facet" if i % 2 == 0 else "unresolvable",
                            "detail": "missing",
                        }
                        for i in range(7)
                    ],
                ],
            }
        ],
        "violations": [
            {
                "rule": f"R22.{i}-report-only-validation-rule",
                "path": (
                    f"onboarding/mcp/src/agents_remember/application/subpkg_{i}/"
                    f"very_long_module_name_for_path_{i:02d}.py.json"
                ),
                "message": (
                    "report-only observation text explaining stale reference anchor drift across "
                    "multiple candidate symbols and requiring careful follow-up review before "
                    "leaf closeout certification completes cleanly across the repository"
                ),
            }
            for i in range(8)
        ],
        "notes": [
            f"note {i}: revised invariant carries no explicit title yet and should be checked "
            "alongside dependent confirmations before finalizing the leaf worklist"
            for i in range(3)
        ],
        "written": [
            f"knowledge/invariants/INV-AAA{i:03d}-long-descriptive-slug.json" for i in range(1, 19)
        ],
    }
    written_whole = write_answer(
        written_doc,
        "/tmp/worktrees/agents-remember/01_demo-ar/reports/handoff-report-1234567890abcdef.json",
        None,
    )
    KnowledgeWriteResponse.model_validate(written_whole)
    written_compact = compact_write_answer(written_whole)
    assert len(written_compact["recordsSummary"]) == 15
    assert written_compact["recordsSummaryTruncated"] is True
    assert written_compact["recordsSummary"][0] == {
        "id": "INV-AAA001",
        "kind": "failure_mode",
        "action": "updated",
        "revision": 1,
    }
    assert all(len(row["message"]) <= 120 for row in written_compact["violations"])
    ev = written_compact["evidenceSummary"]
    assert (
        ev["entries"],
        ev["totalTests"],
        ev["proofWritten"],
        ev["needsFacet"],
        ev["unresolvable"],
    ) == (
        1,
        8,
        1,
        4,
        3,
    )
    assert len(ev["missingSamples"]) == 5
    assert ev["missingSamples"][0] == {
        "entryId": "INV-AAA001",
        "test": "mcp/tests/test_missing_suite_0.py::Suite::test_behavior_case_0",
        "state": "needs_facet",
    }
    assert "INV-AAA001" in ev["nextAction"]
    assert "mcp/tests/test_missing_suite_0.py::Suite::test_behavior_case_0" in ev["nextAction"]
    log_path = "/tmp/worktrees/agents-remember/01_demo-ar/logs/ar-tools-2026-12-04/100332-knowledge_write-ab12.json"
    delivered_written = {**written_compact, "log": log_path}
    assert count_response_tokens(delivered_written) <= bound_for("knowledge_write")

    # Overflow short-form for knowledge_write keeps declared outcome fields cleanly <= 400 tokens.
    declared = declared_short_fields("knowledge_write", written_compact, written_whole)
    short, _dropped, _cut = short_form(
        written_compact,
        answer_tokens=1600,
        location=ShortFormLocation(log=log_path),
        count=count_response_tokens,
        declared_fields=declared,
    )
    assert short["state"] == "written"
    assert short["counts"] == written_whole["counts"]
    assert short["reportPath"] == written_whole["reportPath"]
    assert list(short.keys()).index("state") < list(short.keys()).index("log")
    assert count_response_tokens(short) <= TOOL_ANSWER_OVERFLOW_MAX_TOKENS


def test_citation_fix_answer_attaches_authoring_summary_and_rewritten_sample_on_converted() -> None:
    rewritten = [f"onboarding/pkg/mod_{i:02d}.py.json" for i in range(16)]
    whole = {
        "ok": True,
        "status": "converted",
        "dryRun": False,
        "repoId": "agents-remember",
        "documentCount": 20,
        "rewrittenCount": 16,
        "staleCount": 0,
        "unreadableCount": 0,
        "refusedCount": 0,
        "rewrittenSidecars": rewritten,
        "authoring": {
            "authoredCards": ["onboarding/pkg/a.py.md", "onboarding/pkg/b.py.md"],
            "createdSidecars": ["onboarding/pkg/b.py.json"],
            "authoredReferences": 3,
            "reauthoredReferences": 2,
            "removedReferences": 1,
            "unresolvedTargets": [],
            "refused": [],
        },
    }
    ans = citation_fix_answer(whole)
    assert ans["authoringSummary"] == {
        "authoredCardsCount": 2,
        "createdSidecarsCount": 1,
        "authoredReferences": 3,
        "reauthoredReferences": 2,
        "removedReferences": 1,
        "unresolvedCount": 0,
        "refusedCount": 0,
    }
    assert ans["rewrittenSidecarsSample"] == rewritten[:12]
    assert ans["rewrittenSidecarsTruncated"] is True
    assert "authoring" not in ans
    assert "rewrittenSidecars" not in ans
    assert count_response_tokens(ans) <= bound_for("citation_fix")

    # Legacy runs omit converted summaries.
    legacy = citation_fix_answer({"ok": True, "documentCount": 1, "rewrittenSidecars": rewritten})
    assert "authoringSummary" not in legacy
    assert "rewrittenSidecarsSample" not in legacy


def test_memory_quality_check_overflow_short_form_keeps_declared_fields(tmp_path: Path) -> None:
    report_path = (
        "/tmp/worktrees/agents-remember/01_demo-ar/reports/curator-memory-quality-261204.md"
    )
    log_path = (
        "/tmp/worktrees/agents-remember/01_demo-ar/logs/ar-tools-2026-12-04/"
        "100332-memory_quality_check-ab12.json"
    )

    # ok=True: sync/poll whole result carries status, checklist outcome, gate/worklist states, reportPath.
    ok_whole = _answered_quality_response(
        {
            "ok": True,
            "operation": "memory_quality_check",
            "repoId": "agents-remember",
            "checklistStatus": "ready-for-closeout",
            "qualityChecklistStatus": "ready-for-closeout",
            "closeoutReady": True,
            "curatorActionableCount": 0,
            "reportPath": report_path,
            "knowledgeGate": {"state": "passed", "openItemCount": 0, "violationCount": 0},
            "knowledgeWorklist": {"state": "complete", "itemCount": 6},
        }
    )
    ok_answer = quality_result_answer(dict(ok_whole))
    ok_declared = declared_short_fields("memory_quality_check", ok_answer, ok_whole)
    ok_short, _dropped, _cut = short_form(
        ok_answer,
        answer_tokens=1650,
        location=ShortFormLocation(log=log_path),
        count=count_response_tokens,
        declared_fields=ok_declared,
    )
    assert ok_short["ok"] is True
    assert ok_short["overflow"] is True
    assert ok_short["status"] == "passed"
    assert ok_short["checklistStatus"] == "ready-for-closeout"
    assert ok_short["qualityChecklistStatus"] == "ready-for-closeout"
    assert ok_short["closeoutReady"] is True
    assert ok_short["curatorActionableCount"] == 0
    assert ok_short["knowledgeGate"] == {"state": "passed"}
    assert ok_short["knowledgeWorklist"] == {"state": "complete"}
    assert ok_short["reportPath"] == report_path
    assert ok_short["log"] == log_path
    assert ok_short["cut"]["cut"] is True
    assert ok_short["cut"]["log"] == log_path
    assert list(ok_short.keys()).index("status") < list(ok_short.keys()).index("log")
    assert count_response_tokens(ok_short) <= TOOL_ANSWER_OVERFLOW_MAX_TOKENS

    # ok=False: realistic failed MQC whole result routed through complete_tool_response overflow guard.
    fail_whole = _answered_quality_response(
        {
            "ok": False,
            "operation": "memory_quality_check",
            "repoId": "agents-remember",
            "checklistStatus": "action-required",
            "qualityChecklistStatus": "action-required",
            "closeoutReady": False,
            "curatorActionableCount": 7,
            "reportPath": report_path,
            "knowledgeGate": {"state": "refused", "openItemCount": 3, "violationCount": 4},
            "knowledgeWorklist": {"state": "complete", "itemCount": 14},
            "repairFindings": [
                {
                    "check": "knowledge-gate",
                    "code": f"R22.{idx}",
                    "path": f"onboarding/pkg/mod_{idx}.py.json",
                    "document": f"onboarding/pkg/mod_{idx}.py.json",
                    "place": f"pkg/mod_{idx}.py",
                    "reason": f"Finding {idx} requires curator repair.",
                }
                for idx in range(7)
            ],
        }
    )
    fail_answer = quality_result_answer(dict(fail_whole))
    # Force overflow past the 1,500-token MQC bound via a bloated answer field while keeping whole intact.
    bloated_answer = {
        **fail_answer,
        "blocking": [
            {
                "check": "knowledge-gate",
                "code": f"R22.{idx}",
                "document": f"onboarding/mcp/src/agents_remember/pkg/deep/mod_{idx:02d}.py.json",
                "place": f"mcp/src/agents_remember/pkg/deep/mod_{idx:02d}.py:symbol_{idx:02d}",
                "reason": " ".join(f"tok{idx}_{w}" for w in range(45)),
            }
            for idx in range(18)
        ],
    }
    assert count_response_tokens(bloated_answer) > bound_for("memory_quality_check")
    cfg = McpRuntimeConfig(
        config_path=tmp_path / "settings" / "mcp.json",
        coordination_root=tmp_path / "coord",
        workspace_root=tmp_path,
        transcript_root=tmp_path / "coord" / "logs" / "mcp",
        repositories={
            "agents-remember": RepositoryScope(
                repo_id="agents-remember",
                path=tmp_path,
                memory_root=tmp_path,
            )
        },
    )
    with tool_call_context("memory_quality_check", {"mode": "sync"}, config=cfg):
        delivered = complete_tool_response(
            "memory_quality_check",
            dict(fail_whole),
            config=cfg,
            answer=bloated_answer,
        )
    assert delivered["ok"] is False
    assert delivered["overflow"] is True
    assert delivered["status"] == "failed"
    assert delivered["nextAction"] == "memory_quality_check"
    assert delivered["checklistStatus"] == "action-required"
    assert delivered["qualityChecklistStatus"] == "action-required"
    assert delivered["closeoutReady"] is False
    assert delivered["curatorActionableCount"] == 7
    assert delivered["knowledgeGate"] == {"state": "refused"}
    assert delivered["knowledgeWorklist"] == {"state": "complete"}
    assert delivered["reportPath"] == report_path
    assert delivered["cut"]["cut"] is True
    assert delivered["cut"]["log"] == delivered["log"]
    assert Path(delivered["log"]).is_file()
    keys = list(delivered.keys())
    assert keys.index("status") < keys.index("log")
    assert keys.index("nextAction") < keys.index("log")
    assert count_response_tokens(delivered) <= TOOL_ANSWER_OVERFLOW_MAX_TOKENS

    # Type guards reject bool for curatorActionableCount and non-bool for closeoutReady.
    bad_types = declared_short_fields(
        "memory_quality_check",
        {"ok": True},
        {"closeoutReady": "yes", "curatorActionableCount": True},
    )
    assert bad_types == ()


def test_knowledge_write_mik_r110_worst_case_200_char_evidence_and_problems_fits_bound() -> None:
    """5x 200-char missing samples (incl. class-level) + violations + problems fits MIK-R110."""
    stem = (
        "mcp/tests/integration/knowledge_writer/proof_accounting/scenario_long_path/"
        "test_curation_handoff_evidence_verification_and_facet_resolution_case_long_module_name_pad"
    )
    specs = (
        ("TestClassLevelEvidenceProofSuite", "needs_facet", f"'{CLASS_TEST_DETAIL}'; add proofs"),
        ("ProofSuiteOne::test_facet_missing_one", "needs_facet", "resolves at C"),
        ("ProofSuiteTwo::test_unresolvable_two", "unresolvable", "symbol not found"),
        ("ProofSuiteThree::test_facet_three", "needs_facet", "resolves at C"),
        ("ProofSuiteFour::test_unresolvable_4", "unresolvable", "symbol not found"),
    )
    spellings = [f"{stem[: 193 - len(suf)]}_{i}.py::{suf}" for i, (suf, _, _) in enumerate(specs)]
    assert all(len(name) == 200 for name in spellings)
    tests = [{"test": spellings[i], "state": s, "detail": d} for i, (_, s, d) in enumerate(specs)]
    p_msg = "not a test reference; use path::Class::method or {path, symbol} " + "context " * 10
    v_msg = "report-only drift finding " + "detail " * 14
    root = "/tmp/worktrees/agents-remember/01_demo-ar"
    probs = [{"where": f"entries[{i}].f{i % 3}.proofs[1]", "message": p_msg} for i in range(1, 6)]
    viols = [
        {"rule": f"R22.{i}", "path": f"knowledge/INV-A00{i}.json", "message": v_msg}
        for i in range(1, 6)
    ]
    ev_row = {"entry": "E-001", "evidence": spellings, "storedIn": ["INV-AAA001"], "tests": tests}
    doc = _write_document(
        state="planned",
        memoryRoot=f"{root}/memory-01_demo",
        records=[
            {"id": f"INV-AAA00{i}", "kind": "invariant", "action": "updated", "revision": i}
            for i in range(1, 5)
        ],
        evidence=[ev_row],
        problems=probs,
        violations=viols,
        notes=["note 1: revised invariant carries no explicit title yet"],
    )
    whole = write_answer(doc, f"{root}/reports/handoff.json", None)
    compact = compact_write_answer(whole)
    for payload in (whole, compact):
        KnowledgeWriteResponse.model_validate(payload)
    assert compact["state"] == "planned"
    assert len(compact["problems"]) == 3 and compact["problemCount"] == 5
    ev = compact["evidenceSummary"]
    assert (ev["needsFacet"], ev["unresolvable"]) == (3, 2)
    assert [sample["test"] for sample in ev["missingSamples"]] == spellings
    assert all(sample["entryId"] == "E-001" for sample in ev["missingSamples"])
    assert ev["missingSamples"][0]["detail"] == CLASS_TEST_DETAIL
    assert all(tok in ev["nextAction"] for tok in ("E-001", spellings[0], CLASS_TEST_DETAIL))
    log_path = f"{root}/logs/ar-tools-2026-12-04/100332-knowledge_write-ab12.json"
    assert count_response_tokens(compact) <= bound_for("knowledge_write")
    assert count_response_tokens({**compact, "log": log_path}) <= bound_for("knowledge_write")
