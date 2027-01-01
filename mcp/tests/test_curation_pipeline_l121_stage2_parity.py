"""L121 regressions: Stage 2 P1 disposition/context fixes and Council C-06 / P2-1."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.draft import (
    HandoffDraft,
    ProvenanceLedger,
    merge_history_rows,
)
from agents_remember.application.curation_pipeline.prompts import StagePromptContext
from agents_remember.application.curation_pipeline.stage2 import knowledge as stage2_knowledge
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.handles import LocalHandleAllocator
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    Stage2Inputs,
    Stage2Result,
)
from curation_pipeline_test_support import _make_cfg, _make_stage0, _ScriptedBackend


def _new_rule_entry(eid: str, title: str, path: str = "src/a.py") -> dict[str, Any]:
    return {
        "id": eid,
        "title": title,
        "statement": "Enforce strict draft scope.",
        "scope": {"applicability": "all", "conditions": ["c"], "exclusions": ["e"]},
        "admission": {"criteria": ["spans_locations"], "justification": "Spans modules."},
        "target": [{"path": path, "locator": {"kind": "file"}, "rationale": "Owns rule."}],
        "proofs": [],
    }


def test_stage2_p1_and_c06_ungrounded_downgrade_remove_covers_and_merge() -> None:
    """P1-1, C-06(a) strip remove:True on downgrade, P2-1 alignment, and C-06(b) cover dedup."""
    prov = ProvenanceLedger()
    base_ans = {
        "disposition": "changed",
        "diff_quote": "not_in_diff",
        "record_quote": "not_in_record",
        "entries": [{"id": "e1", "invariant_id": "INV-1", "keep": ["statement"]}],
        "history_row": {
            "subject": "INV-1",
            "disposition": "changed",
            "effect": "strengthen",
            "covers": [{"id": "RLZ-1"}, {"handoff": "e1"}],
            "reason": "claimed",
        },
    }
    p_moved = stage2_knowledge.InvariantPrepContext(
        "moved", {"src/a.py": "+x"}, "Rule", False, prov, ["RLZ-1"]
    )
    d1, e1, r1, h1, down1 = stage2_knowledge.prepare_invariant_payload("INV-1", base_ans, p_moved)
    assert down1 and d1 == "moved" and e1 == [] and r1 == []
    assert h1["covers"] == [{"id": "RLZ-1"}] and "effect" not in h1

    p_empty = stage2_knowledge.InvariantPrepContext(
        "moved", {"src/a.py": "+x"}, "Rule", True, prov, []
    )
    d_e, _, _, h_e, _ = stage2_knowledge.prepare_invariant_payload("INV-1", base_ans, p_empty)
    assert d_e == "no_impact" and h_e["disposition"] == "no_impact"

    # Ungrounded remove:True on a required cover strips remove:True and preserves the required cover on moved.
    ans_rm_req = {
        **base_ans,
        "history_row": {**base_ans["history_row"], "covers": [{"id": "RLZ-1", "remove": True}]},
    }
    d_rm, _, _, h_rm, _ = stage2_knowledge.prepare_invariant_payload("INV-1", ans_rm_req, p_moved)
    assert d_rm == "moved" and h_rm["covers"] == [{"id": "RLZ-1"}]

    ans_rm_extra = {
        **base_ans,
        "history_row": {
            **base_ans["history_row"],
            "covers": [{"id": "RLZ-1"}, {"id": "RLZ-2", "remove": True}],
        },
    }
    d_m2, _, _, h_m2, _ = stage2_knowledge.prepare_invariant_payload("INV-1", ans_rm_extra, p_moved)
    assert d_m2 == "moved" and h_m2["covers"] == [{"id": "RLZ-1"}]

    # C-06(b): merge_history_rows deduplicates string vs object cover spellings.
    m_a = merge_history_rows(
        {"subject": "INV-1", "disposition": "moved", "covers": ["RLZ-AAAAAA"]},
        {
            "subject": "INV-1",
            "disposition": "changed",
            "effect": "clarify",
            "covers": [{"id": "RLZ-AAAAAA"}],
        },
    )
    m_b = merge_history_rows(
        {
            "subject": "INV-1",
            "disposition": "changed",
            "effect": "clarify",
            "covers": [{"id": "RLZ-AAAAAA"}],
        },
        {"subject": "INV-1", "disposition": "moved", "covers": ["RLZ-AAAAAA"]},
    )
    assert m_a["covers"] == [{"id": "RLZ-AAAAAA"}] and m_b["covers"] == [{"id": "RLZ-AAAAAA"}]


def test_stage2_p1_duplicate_iid_merge_preserves_stale_precedence(tmp_path: Path) -> None:
    """P1-2: duplicate iid rows merge stale_invariant precedence and union owned/required covers."""
    cfg = _make_cfg(tmp_path / "dup")
    dup_bundle = {
        "linkedItems": [
            {
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-DUP1",
                "anchors": [{"entryId": "RLZ-TOUCH", "path": "src/a.py", "class": "touched"}],
                "hunks": [{"path": "src/a.py"}],
            }
        ],
        "obligations": {
            "worklistItems": [
                {
                    "kind": "stale_invariant",
                    "subject": "INV-DUP1",
                    "facts": {"entries": [{"id": "RLZ-STALE", "path": "src/b.py"}]},
                }
            ]
        },
        "invariantCatalog": {"INV-DUP1": {"id": "INV-DUP1", "title": "Dup", "statement": "Keep."}},
    }
    raw_dup, owned_dup = stage2_knowledge._collect_invariant_rows(
        Stage2Inputs(
            cfg,
            _make_stage0(bundle=dup_bundle, file_diffs={"src/a.py": "+a\n", "src/b.py": "+b\n"}),
            dup_bundle,
            BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys"),
            HandoffDraft(),
            ProvenanceLedger(),
        ),
        Stage2Result(),
    )
    assert raw_dup["INV-DUP1"]["kind"] == "stale_invariant"
    assert owned_dup["INV-DUP1"] == frozenset({"RLZ-STALE", "RLZ-TOUCH"})
    assert set(raw_dup["INV-DUP1"]["required_cover_ids"]) == {"RLZ-STALE", "RLZ-TOUCH"}


def test_stage2_p1_same_file_unions_owned_and_rank_guards_outcomes(tmp_path: Path) -> None:
    """P1-2: _run_same_file unions owned IDs across files and rank-guards invariant_outcomes."""
    cfg = _make_cfg(tmp_path / "sf")
    same_by_file = {
        "src/a.py": [
            {
                "id": "INV-M",
                "title": "M",
                "statement": "Strict check.",
                "owned_entry_ids": ["RLZ-A1"],
            }
        ],
        "src/b.py": [
            {
                "id": "INV-M",
                "title": "M",
                "statement": "Strict check.",
                "owned_entry_ids": ["RLZ-B2"],
            }
        ],
    }
    reply = {
        "items": [
            {
                "id": "src/a.py::INV-M",
                "verdict": "changed",
                "diff_quote": "alpha(x)",
                "record_quote": "Strict check.",
                "entries": [],
                "records": [],
                "history_row": {
                    "subject": "INV-M",
                    "disposition": "changed",
                    "effect": "strengthen",
                    "covers": [{"id": "RLZ-B2"}],
                    "reason": "a",
                },
            },
            {
                "id": "src/b.py::INV-M",
                "verdict": "extended",
                "diff_quote": "beta(y)",
                "record_quote": "Strict check.",
                "entries": [
                    {
                        "id": "sf-b",
                        "invariant_id": "INV-M",
                        "keep": ["statement"],
                        "target": [
                            {"path": "src/b.py", "locator": {"kind": "file"}, "rationale": "r"}
                        ],
                    }
                ],
                "records": [],
                "history_row": {"subject": "INV-M", "disposition": "extended", "reason": "b"},
            },
        ]
    }
    cl_sf = BatchModelClient(backend=_ScriptedBackend(replies=[reply]), system_prompt="sys")
    s2_sf = Stage2Result(stored_base_by_id={"INV-M": {"id": "INV-M", "statement": "Strict check."}})
    stage2_knowledge._run_same_file(
        Stage2Inputs(
            cfg,
            _make_stage0(file_diffs={"src/a.py": "+alpha(x)\n", "src/b.py": "+beta(y)\n"}),
            {},
            cl_sf,
            HandoffDraft(),
            ProvenanceLedger(),
        ),
        s2_sf,
        StagePromptContext(leaf_id="L121", task_doc_ref="leaf.json"),
        LocalHandleAllocator(run_tag="s2a"),
        same_by_file,
    )
    assert cl_sf.telemetry.item_reasks == 0
    assert s2_sf.invariant_outcomes["INV-M"]["disposition"] == "changed"


def test_stage2_p1_delete_only_hunks_and_route_matched_family_briefs(tmp_path: Path) -> None:
    """P1-3 deleteOnly admits only no_invariant; P1-4 route-matched families stay Tier 1."""
    del_item = {
        "id": "hunk:sha256:" + "d" * 64,
        "path": "src/a.py",
        "facts": {"deleteOnly": True, "admits": ["no_invariant"]},
    }
    err_auth = stage2_knowledge._validate_unexplained(
        del_item, {"decision": "author", "entries": [_new_rule_entry("e1", "T")]}, frozenset()
    )
    assert err_auth is not None and "unadmitted_decision" in err_auth
    err_att = stage2_knowledge._validate_unexplained(
        del_item,
        {
            "decision": "attach",
            "entries": [
                {
                    "id": "e2",
                    "invariant_id": "INV-1",
                    "keep": ["statement"],
                    "target": [{"path": "src/a.py", "locator": {"kind": "file"}, "rationale": "r"}],
                }
            ],
        },
        frozenset({"INV-1"}),
    )
    assert err_att is not None and "unadmitted_decision" in err_att
    assert (
        stage2_knowledge._validate_unexplained(
            del_item, {"decision": "no_invariant", "reason": "ok"}, frozenset()
        )
        is None
    )

    long_g = "G" * 260
    fb = {
        "familyCatalog": [
            {
                "id": "FAM-R1",
                "title": "R",
                "guarantee": long_g,
                "members": ["INV-1"],
                "routes": ["mcp/src/agents_remember"],
            },
            {
                "id": "FAM-ROOT",
                "title": "Root",
                "guarantee": long_g,
                "members": ["INV-2"],
                "routes": ["."],
            },
            {
                "id": "FAM-FAR",
                "title": "Far",
                "guarantee": long_g,
                "members": ["INV-3"],
                "routes": ["dashboard/src"],
            },
        ]
    }
    briefs = stage2_relations._active_family_briefs(
        Stage2Inputs(
            _make_cfg(tmp_path / "briefs"),
            _make_stage0(
                bundle=fb, file_diffs={"mcp/src/agents_remember/application/foo.py": "+x\n"}
            ),
            fb,
            BatchModelClient(backend=_ScriptedBackend([]), system_prompt="sys"),
            HandoffDraft(),
            ProvenanceLedger(),
        ),
        Stage2Result(),
    )
    by_id = {b["id"]: b for b in briefs}
    assert by_id["FAM-R1"]["tier"] == 1 and by_id["FAM-R1"]["guarantee"] == long_g
    assert by_id["FAM-ROOT"]["tier"] == 1 and by_id["FAM-ROOT"]["guarantee"] == long_g
    assert by_id["FAM-FAR"]["tier"] == 2 and len(by_id["FAM-FAR"]["guarantee"]) <= 220
