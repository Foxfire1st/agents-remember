"""Shared GuaranteeFormalEvidence tests across knowledge_read and Intent Reviewer.

Verifies byte-for-byte semantic parity across all 6 statuses (verified, stale, failed, unverified,
exception, incomplete), disputed assumptions, uncovered clauses, partial/unknown scope, and
upstream/downstream FCL-* chains; plus INV-FM7P08 token budgets, INV-AZM0WS single OpenedCodeTree,
INV-SDDMXE prefiltered impact reads, INV-TT65V5 retired search exclusion, INV-8F35XR PRF-*
separation, and INV-1VRJ6K cold-open stage telemetry preservation.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from agents_remember.application.knowledge_currentness import CodeTree
from agents_remember.application.knowledge_currentness import observe as observe_mod
from agents_remember.application.knowledge_reader import paths as reader_paths
from agents_remember.application.knowledge_reader import selection as selection_mod
from agents_remember.application.knowledge_reader.formal_evidence import FormalEvidenceReader
from agents_remember.application.knowledge_reader.truth import record_view
from agents_remember.application.review_tree_comparison import side_formal_evidence
from agents_remember.application.review_tree_knowledge import (
    read_review_trees,
    resolve_tree_comparison,
)
from agents_remember.application.verification_impact.sqlite_view import SqliteFormalGraphView
from agents_remember.mcp.tools.knowledge import ReadToolRequest, knowledge_read_payload
from agents_remember.memory.knowledge_index.projection import text_uuid
from agents_remember.models.tokens import count_response_tokens
from agents_remember.serving.review_open_stages import (
    STAGE_STATES,
    ReviewStageRegistry,
    stage_read,
)
from agents_remember.serving.review_trees import ReviewTreesQuery
from fv3_r05_evidence_test_support import FormalFixture, build_fixture, open_selection


def _mcp_read(fix: FormalFixture, request: ReadToolRequest) -> dict[str, Any]:
    return knowledge_read_payload(
        request,
        workspace_root=str(fix.root),
        coordination_root=str(fix.coord),
        repositories=fix.repos,
    )


def _assert_guarantee_parity(
    fix: FormalFixture,
    guarantees: dict[str, Any],
    selector_map: dict[str, str],
) -> None:
    expected_statuses = {
        "INV-FV0501": ("verified", "declared"),
        "INV-FV0502": ("verified", "partial"),
        "INV-FV0503": ("stale", "declared"),
        "FAM-FV0501": ("stale", "declared"),
        "INV-FV0505": ("failed", "declared"),
        "INV-FV0506": ("exception", "declared"),
        "INV-FV0507": ("unverified", "none"),
    }
    with open_selection(fix) as sel:
        for gid, (exp_status, exp_scope) in expected_statuses.items():
            assert selector_map[text_uuid("identity", gid)] == gid
            reader_doc = record_view(sel, gid)
            assert reader_doc is not None
            assert reader_doc["formalEvidence"] == guarantees[gid], gid
            assert guarantees[gid]["status"] == exp_status, gid
            assert guarantees[gid]["scopeState"] == exp_scope, gid

            mcp_full = _mcp_read(
                fix,
                ReadToolRequest(
                    memory_root=str(fix.memory),
                    view="record",
                    record_id=gid,
                    compact=False,
                ),
            )
            assert mcp_full["state"] == "view", mcp_full
            assert mcp_full["formalEvidence"] == guarantees[gid], gid


def test_byte_for_byte_parity_across_knowledge_read_and_review_trees(tmp_path: Path) -> None:
    """knowledge_read and Intent Reviewer produce identical GuaranteeFormalEvidence across all statuses."""

    fix = build_fixture(tmp_path)
    complete_res = read_review_trees(
        fix.config,
        ReviewTreesQuery(repository_id="demo", master="261222_fv3-r05", leaf_id="261222-FV3-L5"),
    )
    overview_res = read_review_trees(
        fix.config,
        ReviewTreesQuery(
            repository_id="demo",
            master="261222_fv3-r05",
            leaf_id="261222-FV3-L5",
            view="overview",
        ),
    )
    assert complete_res.state == "trees", complete_res
    assert overview_res.state == "trees", overview_res
    complete_wire = complete_res.model_dump(mode="json", by_alias=True, exclude_none=True)
    overview_wire = overview_res.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert complete_wire["formal_evidence"] == overview_wire["formal_evidence"]

    after_side = complete_wire["formal_evidence"]["after"]
    assert after_side["state"] == "available"
    assert after_side["has_formal_surface"] is True
    guarantees = after_side["guarantees"]
    _assert_guarantee_parity(fix, guarantees, after_side["selector_map"])

    assert guarantees["INV-FV0502"]["uncoveredClauses"] == ["rollback timeout recovery path"]
    assert guarantees["INV-FV0503"]["disputedAssumptionIds"] == ["ASM-FV0501"]
    assert guarantees["INV-FV0503"]["downstreamClaimIds"] == ["FCL-FV0504"]
    assert guarantees["FAM-FV0501"]["upstreamClaimIds"] == ["FCL-FV0503"]
    assert "upstream_claim_changed" in guarantees["FAM-FV0501"]["triggers"]
    assert any(
        "negative control" in reason or "failed" in reason
        for reason in guarantees["INV-FV0505"]["reasons"]
    )
    assert guarantees["INV-FV0506"]["status"] == "exception"
    assert guarantees["INV-FV0506"]["exceptions"][0]["valid"] is True
    assert guarantees["INV-FV0501"]["sourcePaths"] == ["knowledge/formal-sources/ok/main.bend"]


def test_review_trees_before_after_exception_drift(tmp_path: Path) -> None:
    """Mutating exception-bound code leaves before=exception and turns after=stale with invalid exception."""

    fix = build_fixture(tmp_path)
    (fix.code / "src/exception.py").write_text(
        "def exception_guard() -> bool:\n    return False\n", encoding="utf-8"
    )
    drifted = read_review_trees(
        fix.config,
        ReviewTreesQuery(repository_id="demo", master="261222_fv3-r05", leaf_id="261222-FV3-L5"),
    )
    assert drifted.state == "trees" and drifted.formal_evidence is not None
    assert drifted.formal_evidence.before.guarantees["INV-FV0506"].status == "exception"
    assert drifted.formal_evidence.after.guarantees["INV-FV0506"].status == "stale"
    assert drifted.formal_evidence.after.guarantees["INV-FV0506"].exceptions[0].valid is False


def _assert_incomplete_claim_parity(fix: FormalFixture, embedded_claim_status: str) -> None:
    direct_claim = _mcp_read(
        fix,
        ReadToolRequest(
            memory_root=str(fix.memory), view="record", record_id="FCL-FV0501", compact=True
        ),
    )
    assert direct_claim["state"] == "view", direct_claim
    assert direct_claim["formalStatus"]["status"] == embedded_claim_status
    assert direct_claim["formalEvidence"]["status"] == "incomplete"
    assert direct_claim["formalEvidence"]["statusCounts"] == {"incomplete": 1}
    assert direct_claim["formalEvidence"]["claims"][0]["status"] == embedded_claim_status

    batch = _mcp_read(
        fix,
        ReadToolRequest(
            memory_root=str(fix.memory),
            view="records",
            record_ids=("INV-FV0501", "FCL-FV0501"),
        ),
    )
    assert batch["state"] == "view", batch
    batch_by_id = {row["id"]: row for row in batch["payload"]["records"]}
    assert batch_by_id["INV-FV0501"]["formalEvidence"]["status"] == "incomplete"
    assert batch_by_id["INV-FV0501"]["formalEvidence"]["statusCounts"] == {"incomplete": 1}
    assert batch_by_id["FCL-FV0501"]["formalStatus"] == embedded_claim_status
    assert batch_by_id["FCL-FV0501"]["formalEvidence"]["statusCounts"] == {"incomplete": 1}

    impact = _mcp_read(
        fix,
        ReadToolRequest(
            memory_root=str(fix.memory),
            view="impact",
            files=("src/verified.py",),
            compact=True,
        ),
    )
    assert impact["state"] == "view", impact
    assert impact["payload"]["formalIncomplete"]
    assert impact["payload"]["formalEvidence"]["INV-FV0501"]["status"] == "incomplete"
    assert impact["payload"]["formalEvidence"]["INV-FV0501"]["statusCounts"] == {"incomplete": 1}
    impact_claim = next(c for c in impact["payload"]["formalClaims"] if c["id"] == "FCL-FV0501")
    assert impact_claim["status"] == embedded_claim_status


def test_incomplete_status_never_folds_into_unverified_or_verified(tmp_path: Path) -> None:
    """FVI-A41: corrupt proof package forces explicit incomplete status across reader, claims, and review."""

    fix = build_fixture(tmp_path)
    corrupt = fix.memory / "knowledge/proof-packages/PPK-CORRUPT.json"
    corrupt.write_text("{not valid json", encoding="utf-8")

    review = read_review_trees(
        fix.config,
        ReviewTreesQuery(repository_id="demo", master="261222_fv3-r05", leaf_id="261222-FV3-L5"),
    )
    assert review.state == "trees" and review.formal_evidence is not None
    review_wire = review.model_dump(mode="json", by_alias=True, exclude_none=True)
    after_guarantees = review_wire["formal_evidence"]["after"]["guarantees"]

    with open_selection(fix) as sel:
        for gid in ("INV-FV0501", "INV-FV0507"):
            assert after_guarantees[gid]["status"] == "incomplete", gid
            assert after_guarantees[gid]["scopeState"] == "unknown", gid
            assert after_guarantees[gid]["incompleteDiagnostics"], gid
            reader_doc = record_view(sel, gid)
            assert reader_doc is not None
            assert reader_doc["formalEvidence"] == after_guarantees[gid]

    inv_ev = after_guarantees["INV-FV0501"]
    assert inv_ev["statusCounts"] == {"incomplete": 1}
    assert inv_ev["claims"][0]["claimId"] == "FCL-FV0501"
    embedded_claim_status = inv_ev["claims"][0]["status"]
    assert embedded_claim_status == "incomplete"
    assert inv_ev["claims"][0]["incompleteDiagnostics"]
    _assert_incomplete_claim_parity(fix, embedded_claim_status)


def test_compact_vs_direct_record_budgets(tmp_path: Path) -> None:
    """INV-FM7P08: INV/FAM/ASM compact summaries omit run blobs; direct FCL/PPK keep full evidence."""

    fix = build_fixture(tmp_path)
    for rid, exp_status in (
        ("INV-FV0501", "verified"),
        ("FAM-FV0501", "stale"),
        ("ASM-FV0501", "stale"),
    ):
        for compact in (None, True):
            ans = _mcp_read(
                fix,
                ReadToolRequest(
                    memory_root=str(fix.memory),
                    view="record",
                    record_id=rid,
                    compact=compact,
                ),
            )
            assert ans["state"] == "view", ans
            assert count_response_tokens(ans) <= 5000
            fe = ans["formalEvidence"]
            assert fe["status"] == exp_status
            assert "packages" not in fe
            assert "claims" not in fe

    for rid in ("FCL-FV0501", "PPK-FV0501"):
        ans = _mcp_read(
            fix,
            ReadToolRequest(
                memory_root=str(fix.memory),
                view="record",
                record_id=rid,
                compact=True,
            ),
        )
        assert ans["state"] == "view", ans
        assert count_response_tokens(ans) <= 5000
        fe = ans["formalEvidence"]
        assert fe["packages"], rid
        run = fe["packages"][0]["latestRun"]
        assert run["checkedDeclarations"], rid
        assert any(decl["name"] == "thm_verified" for decl in run["checkedDeclarations"])
        if rid == "FCL-FV0501":
            assert ans["formalStatus"]["status"] == "verified"


def test_records_batch_budget_and_parity(tmp_path: Path) -> None:
    """INV-FM7P08: batch view='records' stays <= 5,000 tokens per page and keeps formal parity."""

    fix = build_fixture(tmp_path)
    requested = (
        "INV-FV0501",
        "FAM-FV0501",
        "ASM-FV0501",
        "FCL-FV0501",
        "PPK-FV0501",
        "INV-FV0506",
        "INV-FV0507",
    )
    by_id: dict[str, dict[str, Any]] = {}
    cursor: str | None = None
    while True:
        batch = _mcp_read(
            fix,
            ReadToolRequest(
                memory_root=str(fix.memory),
                view="records",
                record_ids=requested,
                continuation=cursor,
            ),
        )
        assert batch["state"] == "view", batch
        assert count_response_tokens(batch) <= 5000
        for row in batch["payload"]["records"]:
            by_id[row["id"]] = row
        cursor = batch.get("continuation")
        if cursor is None:
            break
    assert set(by_id) == set(requested)
    assert by_id["INV-FV0501"]["formalEvidence"]["status"] == "verified"
    assert "packages" not in by_id["INV-FV0501"]["formalEvidence"]
    assert by_id["FAM-FV0501"]["formalEvidence"]["status"] == "stale"
    assert by_id["ASM-FV0501"]["formalEvidence"]["disputedAssumptionIds"] == ["ASM-FV0501"]
    assert by_id["INV-FV0506"]["formalEvidence"]["status"] == "exception"
    assert by_id["INV-FV0507"]["formalEvidence"]["status"] == "unverified"
    assert by_id["FCL-FV0501"]["formalEvidence"]["latestRun"]["checkedDeclarations"]
    assert by_id["PPK-FV0501"]["latestRun"]["checkedDeclarations"]
    assert by_id["PPK-FV0501"]["formalEvidence"]["status"] == "exception"


def test_impact_prefilters_via_sqlite_edges_and_honors_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INV-SDDMXE + INV-FM7P08: single-file impact never calls all_claims() and stays <= 3,150 tokens."""

    fix = build_fixture(tmp_path)

    def _forbid_all_claims(self: SqliteFormalGraphView) -> Any:
        raise AssertionError("impact_view must never call SqliteFormalGraphView.all_claims()")

    monkeypatch.setattr(SqliteFormalGraphView, "all_claims", _forbid_all_claims)

    impact_nosidecar = _mcp_read(
        fix,
        ReadToolRequest(
            memory_root=str(fix.memory),
            view="impact",
            files=("src/nosidecar.py",),
            compact=True,
        ),
    )
    assert impact_nosidecar["state"] == "view", impact_nosidecar
    assert count_response_tokens(impact_nosidecar) <= 3500
    assert count_response_tokens(impact_nosidecar["payload"]) <= 3150
    payload = impact_nosidecar["payload"]
    nosidecar_claims = {c["id"] for c in payload["formalClaims"]}
    assert nosidecar_claims == {"FCL-FV0501", "FCL-FV0503", "FCL-FV0506"}
    assert "FCL-FV0508" not in nosidecar_claims
    assert {a["id"] for a in payload["formalAssumptions"]} == {"ASM-FV0501", "ASM-FV0502"}
    assert payload["formalEvidence"]["INV-FV0501"]["status"] == "verified"

    impact_other = _mcp_read(
        fix,
        ReadToolRequest(
            memory_root=str(fix.memory),
            view="impact",
            files=("other/unrelated.py",),
            compact=True,
        ),
    )
    assert impact_other["state"] == "view", impact_other
    assert count_response_tokens(impact_other["payload"]) <= 3150
    assert [c["id"] for c in impact_other["payload"]["formalClaims"]] == ["FCL-FV0508"]

    impact_chain = _mcp_read(
        fix,
        ReadToolRequest(
            memory_root=str(fix.memory),
            view="impact",
            files=("src/chain.py",),
            compact=True,
        ),
    )
    assert impact_chain["state"] == "view", impact_chain
    assert count_response_tokens(impact_chain["payload"]) <= 3150
    claim_ids = {c["id"] for c in impact_chain["payload"]["formalClaims"]}
    assert claim_ids == {"FCL-FV0503", "FCL-FV0504"}
    assert "FCL-FV0508" not in claim_ids
    asm_ids = {a["id"] for a in impact_chain["payload"]["formalAssumptions"]}
    assert "ASM-FV0501" in asm_ids


def test_single_opened_code_tree_per_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """INV-AZM0WS: each knowledge_read call and review side opens at most one OpenedCodeTree."""

    fix = build_fixture(tmp_path)
    calls: list[Any] = []
    real_open = observe_mod.open_code_tree

    def _counting_open(tree: CodeTree | None) -> observe_mod.OpenedCodeTree:
        calls.append(tree)
        return real_open(tree)

    monkeypatch.setattr(observe_mod, "open_code_tree", _counting_open)
    monkeypatch.setattr(selection_mod, "open_code_tree", _counting_open)

    for request in (
        ReadToolRequest(memory_root=str(fix.memory), view="record", record_id="INV-FV0506"),
        ReadToolRequest(
            memory_root=str(fix.memory),
            view="records",
            record_ids=("INV-FV0501", "INV-FV0506", "FCL-FV0506", "PPK-FV0501"),
        ),
        ReadToolRequest(
            memory_root=str(fix.memory),
            view="impact",
            files=("src/exception.py", "src/verified.py"),
            compact=True,
        ),
        ReadToolRequest(
            memory_root=str(fix.memory),
            view="search",
            query="obsidian formal",
            kinds=("formal_claim", "assumption", "invariant"),
        ),
    ):
        calls.clear()
        answer = _mcp_read(fix, request)
        assert answer["state"] == "view", answer
        assert len(calls) <= 1, (request.view, len(calls))

    resolved = resolve_tree_comparison(
        fix.config,
        ReviewTreesQuery(repository_id="demo", master="261222_fv3-r05", leaf_id="261222-FV3-L5"),
    )
    assert isinstance(resolved, tuple)
    _, trees = resolved
    calls.clear()
    side_formal_evidence(trees)
    assert len(calls) <= 2, len(calls)


def test_search_surfaces_live_formal_records_and_excludes_retired(tmp_path: Path) -> None:
    """INV-TT65V5: view='search' returns live ASM-*/FCL-*/PPK-* with formalStatus and drops retired."""

    fix = build_fixture(tmp_path)
    res = _mcp_read(
        fix,
        ReadToolRequest(
            memory_root=str(fix.memory),
            view="search",
            query="obsidian formal",
            kinds=("assumption", "formal_claim", "proof_package"),
        ),
    )
    assert res["state"] == "view", res
    assert count_response_tokens(res) <= 3500
    found_ids = {row["id"] for row in res["payload"]["results"]}
    assert "FCL-FV0501" in found_ids
    assert "FCL-FV0599" not in found_ids
    assert "ASM-FV0599" not in found_ids
    assert "PPK-FV0599" not in found_ids

    asm_res = _mcp_read(
        fix,
        ReadToolRequest(
            memory_root=str(fix.memory),
            view="search",
            query="monotonic lattice clock",
            kinds=("assumption",),
        ),
    )
    assert asm_res["state"] == "view", asm_res
    asm_row = next(r for r in asm_res["payload"]["results"] if r["id"] == "ASM-FV0501")
    assert asm_row["formalStatus"] == "stale"
    assert asm_row["formalEvidence"]["disputedAssumptionIds"] == ["ASM-FV0501"]


def test_formal_proofs_remain_strictly_separate_from_test_proofs_and_without_proof(
    tmp_path: Path,
) -> None:
    """INV-8F35XR: verified formal claims never satisfy without_proof or collapse into PRF-* proofs."""

    fix = build_fixture(tmp_path)
    with open_selection(fix) as sel:
        wp = reader_paths.without_proof(sel, None)
        without_ids = {row["id"] for row in wp["invariants"]}
        assert "INV-FV0501" in without_ids
        assert "INV-FV0507" not in without_ids

        reader = FormalEvidenceReader.from_selection(sel)
        assert reader.guarantee_evidence("INV-FV0501").status == "verified"
        assert reader.guarantee_evidence("INV-FV0507").status == "unverified"

        doc = record_view(sel, "INV-FV0501")
        assert doc is not None
        assert doc["invariant"]["proofs"] == []
        assert doc["formalEvidence"]["status"] == "verified"


def test_review_cold_open_stage_telemetry_preserved(tmp_path: Path) -> None:
    """INV-1VRJ6K: attaching formal_evidence preserves cold-open stage telemetry and byte-identical replies."""

    fix = build_fixture(tmp_path)
    query = ReviewTreesQuery(
        repository_id="demo",
        master="261222_fv3-r05",
        leaf_id="261222-FV3-L5",
        view="overview",
    )
    unobserved = read_review_trees(fix.config, query)
    registry = ReviewStageRegistry()
    table = registry.begin("fv3-r05-check", leaf=("demo", "261222_fv3-r05", "261222-FV3-L5"))
    with stage_read(table, "/api/review/trees", close_after=False):
        observed = read_review_trees(fix.config, query)

    assert observed.state == "trees"
    assert observed.formal_evidence is not None
    assert observed.model_dump(
        mode="json", by_alias=True, exclude_none=True
    ) == unobserved.model_dump(mode="json", by_alias=True, exclude_none=True)
    snap = table.as_json()
    assert snap["open"] == "fv3-r05-check"
    assert snap["sides"], snap
    for side_info in snap["sides"]:
        assert side_info["cache"] in STAGE_STATES
    assert json.loads(
        json.dumps(observed.model_dump(mode="json", by_alias=True, exclude_none=True))
    )
