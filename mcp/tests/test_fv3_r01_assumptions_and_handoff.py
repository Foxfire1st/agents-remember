"""Acceptance tests for attributable AssumptionRecord models, durable-ref guard, record_keep, and SQLite FTS."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from agents_remember.application.knowledge_currentness import CodeTree
from agents_remember.application.knowledge_reader.records import link_document
from agents_remember.application.knowledge_reader.selection import ReaderSelection
from agents_remember.application.knowledge_writer import Owner, WriteRequest
from agents_remember.kernel.primitives.runtime_config import RepositoryScope
from agents_remember.mcp.tools.knowledge import ReadToolRequest, knowledge_read_payload
from agents_remember.memory.knowledge_index import (
    RECORD_MODEL_REVISION,
    KnowledgeIndexCache,
)
from agents_remember.models.knowledge_files import canonical_text, parse_document
from agents_remember.models.knowledge_files.assumptions import (
    AssumptionAttribution,
    DurableRef,
    ProducerAssumptionEntry,
    compute_assertion_digest,
    current_assessment_for,
    validate_durable_ref,
)
from agents_remember.models.knowledge_files.documents import record_path
from agents_remember.models.knowledge_files.records import AssumptionRecord
from knowledge_writer_test_support import LEAF_ID, TASK_ID, build_world, tree_bytes
from test_knowledge_currentness import REVIEW, World, _anchor, _body_edit, git
from writer_worklist_test_support import write_knowledge

OWNER = Owner(task=TASK_ID, kind="leaf", id=LEAF_ID)


@pytest.mark.parametrize(
    "bad_path",
    [
        "/home/alice/report.md",
        "/Users/bob/report.md",
        "C:\\Users\\bob\\report.md",
        "D:/work/report.md",
        "file:///tmp/report.md",
        "~/notes/report.md",
        "/var/tmp/agents-remember/out.md",
        "var/tmp/agents-remember/out.md",
        ".agents-remember/role-executions/run.json",
        "scratch/worker/candidate.md",
        "tmp/draft.md",
        ".env",
        "deploy/.env.production",
        ".ssh/id_rsa",
        "keys/id_rsa.pub",
        "config/api_token.json",
        "config/secret.yaml",
        "auth/credentials.json",
        "../outside.md",
    ],
)
def test_durable_ref_guard_rejects_host_scratch_and_secret_paths(bad_path: str) -> None:
    with pytest.raises(ValueError):
        validate_durable_ref(bad_path)
    with pytest.raises(ValueError):
        DurableRef.model_validate({"path": bad_path})
    with pytest.raises(ValueError):
        ProducerAssumptionEntry.model_validate(
            {
                "key": "a1",
                "proposition": "All callers pass normalized paths.",
                "basis": "Validated at intake.",
                "ref": {"path": bad_path},
            }
        )


def test_durable_ref_accepts_durable_paths_and_assumption_record_preserves_legacy_bytes() -> None:
    ref = DurableRef.model_validate({"path": "notes/reports/code-review-r1.md", "locator": "S3"})
    assert ref.model_dump(mode="json") == {
        "path": "notes/reports/code-review-r1.md",
        "kind": "report",
        "locator": "S3",
    }

    legacy = {
        "schema": "ar-assumption/v1",
        "id": "ASM-A1B2C3",
        "revision": 1,
        "origin": {"task": "261001-OLD", "leaf": "261001-OLD-L1"},
        "links": [],
        "proposition": "UTF-8 files only.",
        "basis": "Checked in parser.",
    }
    parsed = parse_document(legacy)
    assert isinstance(parsed, AssumptionRecord)
    assert parsed.attributions == ()
    assert parsed.assessments == ()
    assert canonical_text(parsed.to_document()) == canonical_text(legacy)

    d1 = compute_assertion_digest("UTF-8 files only.", "Checked in parser.")
    with pytest.raises(ValueError, match="explicit null"):
        AssumptionAttribution.model_validate(
            {
                "role": "worker",
                "task": "261222-FV3-L1",
                "summary": "Worker relied on UTF-8.",
                "assertionDigest": d1,
                "ref": {"path": "notes/reports/w.md", "locator": None},
            }
        )


def test_worker_revision_changes_assertion_digest_and_never_inherits_prior_acceptance() -> None:
    d1 = compute_assertion_digest(
        "Inputs are strictly positive.", "Validated by guard.", ("pkg/guard.py",)
    )
    d2 = compute_assertion_digest(
        "Inputs are non-negative.", "Validated by guard.", ("pkg/guard.py",)
    )
    d3 = compute_assertion_digest(
        "Inputs are strictly positive.", "Validated by caller.", ("pkg/guard.py",)
    )
    d4 = compute_assertion_digest(
        "Inputs are strictly positive.", "Validated by guard.", ("pkg/guard.py", "pkg/other.py")
    )
    assert len({d1, d2, d3, d4}) == 4

    record = AssumptionRecord.model_validate(
        {
            "schema": "ar-assumption/v1",
            "id": "ASM-D1G001",
            "revision": 2,
            "origin": {"task": "261222-FV3", "leaf": "261222-FV3-L1"},
            "links": [],
            "proposition": "Inputs are non-negative.",
            "basis": "Validated by guard.",
            "attributions": [
                {
                    "role": "worker",
                    "task": "261222-FV3-L1",
                    "summary": "Initial positive claim.",
                    "assertionDigest": d1,
                },
                {
                    "role": "worker",
                    "task": "261222-FV3-L1",
                    "summary": "Relaxed to non-negative.",
                    "assertionDigest": d2,
                },
            ],
            "assessments": [
                {
                    "role": "reviewer",
                    "task": "261222-FV3-L1",
                    "stance": "accepted",
                    "reason": "Checked strict positivity in round 1.",
                    "assessedAssertionDigest": d1,
                    "round": 1,
                }
            ],
        }
    )
    matched = current_assessment_for(record.assessments, d1)
    assert matched is not None and matched.stance == "accepted"
    assert current_assessment_for(record.assessments, d2) is None


def test_record_keep_append_only_dedup_and_atomic_refusal(tmp_path: Path) -> None:
    world = build_world(tmp_path)
    d1 = compute_assertion_digest("Pair commits stay atomic.", "Enforced by writer.")
    d2 = compute_assertion_digest("Pair commits stay atomic with rollback.", "Enforced by writer.")
    attr1 = {
        "role": "worker",
        "task": LEAF_ID,
        "summary": "Worker relied on atomic commit.",
        "assertionDigest": d1,
        "ref": {"path": "notes/reports/worker-r1.md"},
    }
    attr2 = {
        "role": "worker",
        "task": LEAF_ID,
        "summary": "Worker expanded basis to include rollback.",
        "assertionDigest": d2,
        "ref": {"path": "notes/reports/worker-r2.md", "kind": "report"},
    }
    assess1 = {
        "role": "reviewer",
        "task": LEAF_ID,
        "stance": "accepted",
        "reason": "Verified rollback path.",
        "assessedAssertionDigest": d1,
        "round": 1,
    }
    assess2 = {
        "role": "reviewer",
        "task": LEAF_ID,
        "stance": "disputed",
        "reason": "Rollback assumption needs explicit test.",
        "assessedAssertionDigest": d2,
        "round": 2,
    }

    def _run_write(record: dict[str, Any]) -> Any:
        return write_knowledge(
            WriteRequest(
                memory_root=world.memory,
                code_root=world.code,
                owner=OWNER,
                handoff_path="notes/handoff.json",
                document={"entries": [], "records": [record], "history": []},
                commit=True,
            )
        )

    first = _run_write(
        {
            "key": "asm-1",
            "kind": "assumption",
            "slug": "pair-commits-atomic",
            "fields": {
                "proposition": "Pair commits stay atomic.",
                "basis": "Enforced by writer.",
                "links": [],
                "attributions": [attr1],
                "assessments": [assess1],
            },
        }
    )
    assert first.state == "written", first.render()
    asm_id = first.records[0].id
    asm_path = world.memory / first.records[0].path

    retry = _run_write(
        {
            "key": asm_id,
            "id": asm_id,
            "kind": "assumption",
            "fields": {
                "proposition": "Pair commits stay atomic.",
                "basis": "Enforced by writer.",
                "links": [],
                "attributions": [attr1, attr1],
                "assessments": [assess1, assess1],
            },
        }
    )
    assert retry.state == "written", retry.render()
    stored = json.loads(asm_path.read_text(encoding="utf-8"))
    assert (len(stored["attributions"]), len(stored["assessments"])) == (1, 1)

    appended = _run_write(
        {
            "key": asm_id,
            "id": asm_id,
            "kind": "assumption",
            "fields": {
                "proposition": "Pair commits stay atomic with rollback.",
                "basis": "Enforced by writer.",
                "links": [],
                "attributions": [attr1, attr2],
                "assessments": [assess1, assess2],
            },
        }
    )
    assert appended.state == "written", appended.render()
    stored_after = json.loads(asm_path.read_text(encoding="utf-8"))
    assert (len(stored_after["attributions"]), len(stored_after["assessments"])) == (2, 2)

    mutated_attr1 = {**attr1, "summary": "Silently rewritten summary."}
    bad_ref_attr = {**attr2, "ref": {"path": "/home/secret/.env"}}
    before_bytes = tree_bytes(world.memory)
    for bad_fields in (
        {"attributions": []},
        {"attributions": [attr1]},
        {"attributions": [mutated_attr1, attr2]},
        {"attributions": [attr2, attr1]},
        {"assessments": []},
        {"attributions": [attr1, attr2, bad_ref_attr]},
    ):
        refused = _run_write(
            {
                "key": asm_id,
                "id": asm_id,
                "kind": "assumption",
                "fields": {
                    "proposition": "Pair commits stay atomic with rollback.",
                    "basis": "Enforced by writer.",
                    "links": [],
                    **bad_fields,
                },
            }
        )
        assert refused.refused, f"expected refusal for {bad_fields}"
        assert tree_bytes(world.memory) == before_bytes


def test_sqlite_index_fts_and_code_link_currentness_for_assumptions(tmp_path: Path) -> None:
    assert RECORD_MODEL_REVISION == 2
    world = World(tmp_path / "asm-world")
    code_tree = git(world.code, "rev-parse", "HEAD^{tree}")
    anchor = _anchor(world.code, code_tree, REVIEW, {"kind": "symbol", "name": "_not_listed"})
    d1 = compute_assertion_digest(
        "Zirconium parser validates normalized tokens.",
        "Backed by obsidian tokenizer checks.",
        (REVIEW,),
    )

    live_path = world.memory / record_path("assumption", "ASM-A1V001", "zirconium-parser")
    live_path.parent.mkdir(parents=True, exist_ok=True)
    live_path.write_text(
        canonical_text(
            {
                "schema": "ar-assumption/v1",
                "id": "ASM-A1V001",
                "revision": 1,
                "origin": {"task": "261222-FV3", "leaf": "261222-FV3-L1"},
                "links": [{"relation": "underlies", "target": {**anchor, "path": REVIEW}}],
                "proposition": "Zirconium parser validates normalized tokens.",
                "basis": "Backed by obsidian tokenizer checks.",
                "attributions": [
                    {
                        "role": "worker",
                        "task": "261222-FV3-L1",
                        "summary": "Worker relied on sapphire boundary guard.",
                        "assertionDigest": d1,
                    }
                ],
                "assessments": [
                    {
                        "role": "reviewer",
                        "task": "261222-FV3-L1",
                        "stance": "disputed",
                        "reason": "Reviewer challenged amethyst edge case.",
                        "assessedAssertionDigest": d1,
                        "round": 1,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    retired_path = world.memory / record_path("assumption", "ASM-RET001", "retired-assumption")
    retired_path.write_text(
        canonical_text(
            {
                "schema": "ar-assumption/v1",
                "id": "ASM-RET001",
                "revision": 1,
                "status": "retired",
                "origin": {"task": "261222-FV3", "leaf": "261222-FV3-L1"},
                "links": [],
                "proposition": "Retired quartz assumption must not appear in FTS.",
                "basis": "Zirconium retired basis.",
            }
        ),
        encoding="utf-8",
    )

    cache = KnowledgeIndexCache(tmp_path / "index-cache")
    with cache.for_directory(world.memory) as index:
        for term in ("zirconium", "obsidian", "sapphire", "amethyst", "disputed"):
            ids = [hit.record_id for hit in index.search_fts(term, kinds=("assumption",)).value]
            assert "ASM-A1V001" in ids and "ASM-RET001" not in ids
        assert index.search_fts("quartz", kinds=("assumption",)).value == ()

        asm_links = [lnk for lnk in index.links_to_path(REVIEW).value if lnk.source == "ASM-A1V001"]
        assert len(asm_links) == 1
        sel_current = ReaderSelection(
            repository_id="demo",
            commit="published",
            kind="published",
            memory_repository=world.memory,
            memory_root=world.memory,
            revision=None,
            index=index,
            code_repository=world.code,
            code_tree=CodeTree(repository=world.code, tree=code_tree),
            code_note="test-current",
        )
        assert link_document(index, asm_links[0], sel_current)["targetState"]["state"] == "current"

        world.change({REVIEW: _body_edit()})
        edited_tree = git(world.code, "rev-parse", "HEAD^{tree}")
        sel_stale = ReaderSelection(
            repository_id="demo",
            commit="published",
            kind="published",
            memory_repository=world.memory,
            memory_root=world.memory,
            revision=None,
            index=index,
            code_repository=world.code,
            code_tree=CodeTree(repository=world.code, tree=edited_tree),
            code_note="test-stale",
        )
        assert link_document(index, asm_links[0], sel_stale)["targetState"]["state"] == "stale"

    projects_root = tmp_path / "projects"
    projects_root.mkdir()
    coord = tmp_path / "coord"
    repos = {"demo": RepositoryScope(repo_id="demo", path=world.code, memory_root=world.memory)}
    rec_resp = knowledge_read_payload(
        ReadToolRequest(memory_root=str(world.memory), view="records", record_ids=("ASM-A1V001",)),
        workspace_root=str(projects_root),
        coordination_root=str(coord),
        repositories=repos,
    )
    assert rec_resp["state"] == "view", rec_resp
    rec_row = rec_resp["payload"]["records"][0]
    assert rec_row["proposition"] == "Zirconium parser validates normalized tokens."
    assert len(rec_row["attributions"]) == 1
    assert len(rec_row["assessments"]) == 1

    search_resp = knowledge_read_payload(
        ReadToolRequest(
            memory_root=str(world.memory),
            view="search",
            query="amethyst",
            kinds=("assumption",),
            files=(REVIEW,),
        ),
        workspace_root=str(projects_root),
        coordination_root=str(coord),
        repositories=repos,
    )
    assert search_resp["state"] == "view", search_resp
    assert [row["id"] for row in search_resp["payload"]["results"]] == ["ASM-A1V001"]
