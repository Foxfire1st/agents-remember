"""Acceptance tests for 4-site formal-sources carve-outs, SQLite index v9, FTS, directives, worklist, and formalReplay."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any

import anyio
import apsw
import pytest
from agents_remember.application.curation_pipeline.draft import RECORD_SUBDIR_BY_PREFIX
from agents_remember.application.knowledge_worklist.knowledge import KnowledgeSide
from agents_remember.application.knowledge_worklist.touched_records import (
    TOUCHED_RECORD_PREFIXES,
    touched_record_items,
)
from agents_remember.application.task_docs.task_doc_route_review import _route_payload
from agents_remember.cli import knowledge_format
from agents_remember.kernel.primitives.runtime_config import RepositoryScope
from agents_remember.mcp.registration.tasks import register_task_tools
from agents_remember.mcp.tools.knowledge import ReadToolRequest, knowledge_read_payload
from agents_remember.memory.conversion.crossing import merge_trees
from agents_remember.memory.conversion.crossing_writer import merge_with_writers
from agents_remember.memory.knowledge_index import (
    INDEX_FORMAT,
    RECORD_MODEL_REVISION,
    KnowledgeIndexCache,
    build_index,
)
from agents_remember.memory.knowledge_index.tree import (
    MemoryTreeSnapshot,
    directory_snapshot,
    git_tree_snapshot,
    is_indexed_path,
    with_prose_companions,
)
from agents_remember.memory_quality.knowledge_validator.parsed import parse_tree
from agents_remember.memory_quality.knowledge_validator.trees import knowledge_tree_from_directory
from agents_remember.models.curation_pipeline.contracts import RepairDirective
from agents_remember.models.knowledge_files import canonical_text, record_path
from agents_remember.models.knowledge_files.formal import (
    FormalReplayAttestation,
    formal_bytes_sha256,
    formal_declaration_digest,
)
from agents_remember.tasks import ReviewFinding, read_task_doc
from agents_remember.tasks.document_field_effects import (
    TASK_DOCUMENT_FIELD_EFFECTS,
    TaskDocumentFieldEffect,
    validate_task_document_field_effects,
)
from agents_remember.tasks.route_review import ReviewRound
from agents_remember.worktrees.review.directives import (
    DirectiveValidationError,
    validate_memory_block_directives,
)
from agents_remember.worktrees.review_history import ReviewHistoryError, record_task_review
from mcp.server.mcpserver import MCPServer
from mcp.types import TextContent
from pydantic import ValidationError
from test_fv3_r01_task_doc_handoff import _build_handoff_leaf
from test_knowledge_currentness import World, git

from mcp import Client

_ORIGIN: dict[str, Any] = {"task": "261222-TEST", "leaf": "261222-TEST-L2"}
_SRC_BEND = "knowledge/formal-sources/ledger/spec.bend"
_SRC_JSON = "knowledge/formal-sources/ledger/raw-vectors.json"
_SRC_MD = "knowledge/formal-sources/ledger/raw-vectors.md"
_BEND_BYTES = b"def thm_balance : Nat -> Nat = lambda x. x\n"
_RAW_JSON_BYTES = b'{ "not_canonical" : true, "bad_trailing_comma": [1, 2,] }\n'
_BEND_SHA = formal_bytes_sha256(_BEND_BYTES)
_RAW_JSON_SHA = formal_bytes_sha256(_RAW_JSON_BYTES)
_DECL_LIVE = formal_declaration_digest("ledger/thm_balance", "Nat -> Nat")
_DECL_FAM = formal_declaration_digest("ledger/thm_family", "Nat -> Nat")
_DECL_RET = formal_declaration_digest("ledger/thm_legacy", "Nat -> Nat")
_CLOSURE_SHA = formal_bytes_sha256(_BEND_BYTES + _RAW_JSON_BYTES)
_EMITTED_SHA = formal_bytes_sha256(b"emitted-ir-v1")
_KERNEL_SHA = formal_bytes_sha256(b"bendtt-kernel-v1")


def _write_json(path: Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canonical_text(document), encoding="utf-8")


def _seed_formal_world(world: World) -> None:
    for rel, raw in ((_SRC_BEND, _BEND_BYTES), (_SRC_JSON, _RAW_JSON_BYTES)):
        target = world.memory / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    (world.memory / _SRC_MD).write_text("Raw proof notes [999] never parsed.\n", encoding="utf-8")

    _write_json(
        world.memory / record_path("invariant", "INV-FV0001", "balance"),
        {
            "schema": "ar-invariant/v1",
            "id": "INV-FV0001",
            "revision": 2,
            "origin": _ORIGIN,
            "statement": "Ledger transitions conserve total balance.",
            "applicability": "All transfers.",
            "conditions": [],
            "exclusions": [],
            "supersedes": [],
            "admission": {
                "criteria": ["prevents_costly_mistake"],
                "justification": "Prevents ledger balance corruption.",
            },
        },
    )
    _write_json(
        world.memory / record_path("family", "FAM-FV0001", "ledger"),
        {
            "schema": "ar-family/v1",
            "id": "FAM-FV0001",
            "revision": 1,
            "origin": _ORIGIN,
            "title": "Ledger family",
            "guarantee": "Conserves balance across ledger routes.",
            "members": ["INV-FV0001"],
            "routes": ["pkg"],
            "admission": {
                "criteria": ["joint_guarantee"],
                "justification": "Joint balance conservation.",
            },
        },
    )
    _write_json(
        world.memory / record_path("assumption", "ASM-FV0001", "nonneg"),
        {
            "schema": "ar-assumption/v1",
            "id": "ASM-FV0001",
            "revision": 1,
            "origin": _ORIGIN,
            "links": [],
            "proposition": "Transfer amounts are non-negative.",
            "basis": "Checked at API boundary.",
        },
    )
    _write_json(
        world.memory / record_path("proof_package", "PPK-FV0001", "ledger"),
        {
            "schema": "ar-proof-package/v1",
            "id": "PPK-FV0001",
            "revision": 1,
            "origin": _ORIGIN,
            "title": "Ledger Conservation Proof Package",
            "engine": "bend2",
            "toolchainResolutionId": "bend2-0.1.0-pinned",
            "entrypoint": _SRC_BEND,
            "sourceFiles": [
                {"path": _SRC_BEND, "sha256": _BEND_SHA},
                {"path": _SRC_JSON, "sha256": _RAW_JSON_SHA},
            ],
            "latestRun": {
                "outcome": "passed",
                "executedAt": "2026-12-22T16:00:00+00:00",
                "resolutionId": "bend2-0.1.0-pinned",
                "sourceClosureSha256": _CLOSURE_SHA,
                "emittedBendttSha256": _EMITTED_SHA,
                "kernelBinarySha256": _KERNEL_SHA,
                "negativeControlPassed": True,
                "runnerRole": "curator",
                "checkedDeclarations": [
                    {
                        "name": "thm_balance",
                        "emittedName": "ledger/thm_balance",
                        "declarationDigest": _DECL_LIVE,
                    },
                    {
                        "name": "thm_family",
                        "emittedName": "ledger/thm_family",
                        "declarationDigest": _DECL_FAM,
                    },
                ],
            },
        },
    )
    _write_json(
        world.memory / record_path("proof_package", "PPK-FV9999", "retired-pkg"),
        {
            "schema": "ar-proof-package/v1",
            "id": "PPK-FV9999",
            "revision": 1,
            "status": "retired",
            "origin": _ORIGIN,
            "title": "Zirconium Retired Package",
            "engine": "bend2",
            "toolchainResolutionId": "bend2-0.0.9-old",
            "entrypoint": _SRC_BEND,
            "sourceFiles": [{"path": _SRC_BEND, "sha256": _BEND_SHA}],
        },
    )
    _write_json(
        world.memory / record_path("formal_claim", "FCL-FV0001", "balance"),
        {
            "schema": "ar-formal-claim/v1",
            "id": "FCL-FV0001",
            "revision": 1,
            "origin": _ORIGIN,
            "title": "Quasar Balance Conservation Claim",
            "packageId": "PPK-FV0001",
            "declarationName": "thm_balance",
            "declarationDigest": _DECL_LIVE,
            "covers": {
                "targetId": "INV-FV0001",
                "targetRevision": 2,
                "clauseSummary": "Proves exact debit-credit equilibrium.",
                "uncoveredClauses": ["Asynchronous retry deduplication"],
            },
            "assumptions": ["ASM-FV0001"],
            "codeScope": ["pkg/ledger.py", "pkg/transfer.py"],
            "dependsOnClaims": [],
            "exception": {
                "authorizer": "developer",
                "task": "261222-TEST-L2",
                "reason": "Retry window excluded from current model.",
                "boundTargetRevision": 2,
                "boundCodeScopeBlobs": {"pkg/ledger.py": "b" * 40},
                "boundAssumptionRevisions": {"ASM-FV0001": 1},
                "recordedAt": "2026-12-22T16:10:00+00:00",
            },
        },
    )
    _write_json(
        world.memory / record_path("formal_claim", "FCL-FV0002", "family"),
        {
            "schema": "ar-formal-claim/v1",
            "id": "FCL-FV0002",
            "revision": 1,
            "origin": _ORIGIN,
            "title": "Family Composition Theorem",
            "packageId": "PPK-FV0001",
            "declarationName": "thm_family",
            "declarationDigest": _DECL_FAM,
            "covers": {
                "targetId": "FAM-FV0001",
                "targetRevision": 1,
                "clauseSummary": "Composes per-transfer conservation across routes.",
                "uncoveredClauses": [],
            },
            "assumptions": [],
            "codeScope": ["pkg/router.py"],
            "dependsOnClaims": ["FCL-FV0001"],
        },
    )
    _write_json(
        world.memory / record_path("formal_claim", "FCL-FV9999", "retired"),
        {
            "schema": "ar-formal-claim/v1",
            "id": "FCL-FV9999",
            "revision": 1,
            "status": "retired",
            "origin": _ORIGIN,
            "title": "Obsolete Quasar Retired Claim",
            "packageId": "PPK-FV0001",
            "declarationName": "thm_legacy",
            "declarationDigest": _DECL_RET,
            "covers": {
                "targetId": "INV-FV0001",
                "targetRevision": 1,
                "clauseSummary": "Retired legacy claim summary.",
                "uncoveredClauses": ["Obsolete nebula clause"],
            },
            "assumptions": [],
            "codeScope": [],
            "dependsOnClaims": [],
        },
    )
    git(world.memory, "add", "-A")
    git(world.memory, "commit", "-m", "seed formal records and opaque sources")


def test_four_site_opaque_formal_sources_carve_out(tmp_path: Path) -> None:
    world = World(tmp_path / "opaque")
    _seed_formal_world(world)

    # Site 1: KnowledgeTree retains raw formal-sources bytes, while parsed.py skips them cleanly.
    ktree = knowledge_tree_from_directory(world.memory)
    assert ktree.files[_SRC_BEND] == _BEND_BYTES
    assert ktree.files[_SRC_JSON] == _RAW_JSON_BYTES
    parsed = parse_tree(ktree)
    assert parsed.problems == ()
    assert _SRC_MD not in parsed.markdown

    # Site 2: is_indexed_path + with_prose_companions + build_index skip formal-sources/**.
    assert not is_indexed_path(_SRC_JSON)
    assert is_indexed_path(record_path("proof_package", "PPK-FV0001", "ledger"))
    assert is_indexed_path(record_path("formal_claim", "FCL-FV0001", "balance"))
    companions = with_prose_companions(ktree.files)
    assert _SRC_JSON not in companions
    assert _SRC_MD not in companions

    synthetic = MemoryTreeSnapshot(
        key="a" * 40,
        source="git",
        location=str(world.memory),
        files={
            "knowledge/layout.json": ktree.files["knowledge/layout.json"],
            _SRC_JSON: _RAW_JSON_BYTES,
            _SRC_BEND: _BEND_BYTES,
        },
    )
    synthetic_report = build_index(synthetic, tmp_path / "synthetic.sqlite")
    assert synthetic_report.state == "complete"
    assert synthetic_report.problems == ()

    # Site 3: knowledge-format skips formal-sources/** (including invalid JSON) from every entry path,
    # while still formatting knowledge/proof-packages/*.json and preserving dot-directory files.
    dot_json = world.memory / "knowledge" / ".dot-check" / "sample.json"
    dot_json.parent.mkdir(parents=True, exist_ok=True)
    dot_json.write_text('{"b":1,"a":2}\n', encoding="utf-8")
    ppk_file = world.memory / record_path("proof_package", "PPK-FV0001", "ledger")
    ppk_file.write_text(json.dumps(json.loads(ppk_file.read_text("utf-8"))), encoding="utf-8")

    discovered = list(knowledge_format.iter_json_files([world.memory]))
    assert ppk_file in discovered
    assert dot_json in discovered
    assert (world.memory / _SRC_JSON) not in discovered
    assert (
        list(knowledge_format.iter_json_files([world.memory / "knowledge" / "formal-sources"]))
        == []
    )
    assert list(knowledge_format.iter_json_files([world.memory / _SRC_JSON])) == []

    # Rewrite mode reformats PPK + dot-dir JSON and leaves raw invalid JSON in formal-sources untouched.
    rc = knowledge_format.run(argparse.Namespace(paths=[world.memory], check=False))
    assert rc == 0
    assert (world.memory / _SRC_JSON).read_bytes() == _RAW_JSON_BYTES
    assert knowledge_format.run(argparse.Namespace(paths=[world.memory], check=True)) == 0

    # Site 4: crossing.py treats formal-sources/** as opaque raw bytes (never JSON-merged).
    base_map = {_SRC_JSON: b'{"k": 1}\n', _SRC_BEND: b"v0\n", _SRC_MD: b"base md\n"}
    ours_one = {_SRC_JSON: _RAW_JSON_BYTES, _SRC_BEND: b"v0\n", _SRC_MD: b"base md\n"}
    theirs_same = dict(base_map)
    one_side = merge_trees(base_map, ours_one, theirs_same, repository=world.memory)
    assert one_side.conflicts == []
    assert one_side.files[_SRC_JSON] == _RAW_JSON_BYTES

    # Both sides changed a JSON file inside formal-sources/** (disjoint keys that JSON merge would merge!)
    ours_both = {_SRC_JSON: b'{"a": 1, "k": 1}\n', _SRC_MD: b"ours md\n"}
    theirs_both = {_SRC_JSON: b'{"b": 2, "k": 1}\n', _SRC_MD: b"theirs md\n"}
    both = merge_trees(base_map, ours_both, theirs_both, repository=world.memory)
    assert both.files[_SRC_JSON] == ours_both[_SRC_JSON]
    assert any(
        c.path == _SRC_JSON and c.item == "(file)" and "opaque formal source" in c.reason
        for c in both.conflicts
    )
    # Deterministic under merge_with_writers as well.
    both_w = merge_with_writers(
        base_map, ours_both, theirs_both, repository=world.memory, product=None
    )
    assert both_w.files[_SRC_JSON] == ours_both[_SRC_JSON]
    assert any(c.path == _SRC_JSON for c in both_w.conflicts)


def test_sqlite_index_v9_formal_tables_and_reverse_index(tmp_path: Path) -> None:
    world = World(tmp_path / "index-v9")
    _seed_formal_world(world)

    assert INDEX_FORMAT == "ar-knowledge-index/v9"
    assert RECORD_MODEL_REVISION == 2

    cache = KnowledgeIndexCache(tmp_path / "cache")
    with cache.for_directory(world.memory) as index:
        assert index.state.state == "complete"
        assert index.state.problems == ()

        conn = apsw.Connection(str(index.path), flags=apsw.SQLITE_OPEN_READONLY)
        try:
            meta_format = next(
                iter(conn.execute("SELECT value FROM ix_meta WHERE name = 'format'"))
            )[0]
            assert meta_format == "ar-knowledge-index/v9"

            indexes = {
                str(row[0]): str(row[1])
                for row in conn.execute(
                    "SELECT name, sql FROM sqlite_schema WHERE type = 'index' AND tbl_name = 'ix_formal_edge'"
                )
                if row[1] is not None
            }
            assert "ix_formal_edge_target" in indexes
            assert "(target_kind, target_id)" in indexes["ix_formal_edge_target"]

            pkgs = {
                str(r[0]): r
                for r in conn.execute(
                    "SELECT id, revision, status, engine, entrypoint, latest_outcome, "
                    "latest_negative_control_passed FROM ix_formal_package"
                )
            }
            assert set(pkgs) == {"PPK-FV0001", "PPK-FV9999"}
            assert pkgs["PPK-FV0001"] == ("PPK-FV0001", 1, "", "bend2", _SRC_BEND, "passed", 1)
            assert pkgs["PPK-FV9999"] == (
                "PPK-FV9999",
                1,
                "retired",
                "bend2",
                _SRC_BEND,
                None,
                None,
            )

            claims = {
                str(r[0]): r
                for r in conn.execute(
                    "SELECT id, status, package_id, declaration_name, declaration_digest, "
                    "target_id, target_revision, has_exception FROM ix_formal_claim"
                )
            }
            assert set(claims) == {"FCL-FV0001", "FCL-FV0002", "FCL-FV9999"}
            assert claims["FCL-FV0001"] == (
                "FCL-FV0001",
                "",
                "PPK-FV0001",
                "thm_balance",
                _DECL_LIVE,
                "INV-FV0001",
                2,
                1,
            )
            assert claims["FCL-FV0002"][5] == "FAM-FV0001"
            assert claims["FCL-FV0002"][7] == 0
            assert claims["FCL-FV9999"][1] == "retired"

            edges = set(
                conn.execute(
                    "SELECT claim_id, relation, target_kind, target_id FROM ix_formal_edge"
                )
            )
            assert ("FCL-FV0001", "covers", "invariant", "INV-FV0001") in edges
            assert ("FCL-FV0001", "package", "proof_package", "PPK-FV0001") in edges
            assert ("FCL-FV0001", "assumption", "assumption", "ASM-FV0001") in edges
            assert ("FCL-FV0001", "code_scope", "code_file", "pkg/ledger.py") in edges
            assert ("FCL-FV0001", "code_scope", "code_file", "pkg/transfer.py") in edges
            assert ("FCL-FV0002", "covers", "family", "FAM-FV0001") in edges
            assert ("FCL-FV0002", "depends_on_claim", "formal_claim", "FCL-FV0001") in edges

            by_asm = [
                str(r[0])
                for r in conn.execute(
                    "SELECT claim_id FROM ix_formal_edge WHERE target_kind = ? AND target_id = ?",
                    ("assumption", "ASM-FV0001"),
                )
            ]
            assert by_asm == ["FCL-FV0001"]
        finally:
            conn.close()


def test_sqlite_index_v9_live_fts_and_knowledge_read(tmp_path: Path) -> None:
    world = World(tmp_path / "index-v9-fts")
    _seed_formal_world(world)

    cache = KnowledgeIndexCache(tmp_path / "cache")
    with cache.for_directory(world.memory) as index:
        title_hits = [
            h.record_id for h in index.search_fts("Quasar", kinds=("formal_claim",)).value
        ]
        assert title_hits == ["FCL-FV0001"]
        clause_hits = [
            h.record_id
            for h in index.search_fts("debit-credit equilibrium", kinds=("formal_claim",)).value
        ]
        assert clause_hits == ["FCL-FV0001"]
        uncovered_hits = [
            h.record_id
            for h in index.search_fts("retry deduplication", kinds=("formal_claim",)).value
        ]
        assert uncovered_hits == ["FCL-FV0001"]
        assert index.search_fts("nebula", kinds=("formal_claim",)).value == ()
        assert index.search_fts("Zirconium", kinds=("proof_package",)).value == ()
        pkg_hits = [
            h.record_id
            for h in index.search_fts("Ledger Conservation", kinds=("proof_package",)).value
        ]
        assert pkg_hits == ["PPK-FV0001"]

    projects_root = tmp_path / "projects"
    projects_root.mkdir()
    coord = tmp_path / "coord"
    repos = {"repo": RepositoryScope(repo_id="repo", path=world.code, memory_root=world.memory)}
    search_resp = knowledge_read_payload(
        ReadToolRequest(
            memory_root=str(world.memory),
            view="search",
            query="debit-credit equilibrium",
            kinds=("formal_claim",),
        ),
        workspace_root=str(projects_root),
        coordination_root=str(coord),
        repositories=repos,
    )
    assert search_resp["state"] == "view", search_resp
    assert [row["id"] for row in search_resp["payload"]["results"]] == ["FCL-FV0001"]
    rec_resp = knowledge_read_payload(
        ReadToolRequest(
            memory_root=str(world.memory),
            view="records",
            record_ids=("PPK-FV0001", "FCL-FV0001"),
        ),
        workspace_root=str(projects_root),
        coordination_root=str(coord),
        repositories=repos,
    )
    assert rec_resp["state"] == "view", rec_resp
    assert [row["id"] for row in rec_resp["payload"]["records"]] == ["PPK-FV0001", "FCL-FV0001"]


def test_touched_records_excludes_formal_kinds_and_directives_and_draft_recognize_them(
    tmp_path: Path,
) -> None:
    assert "PPK" not in TOUCHED_RECORD_PREFIXES
    assert "FCL" not in TOUCHED_RECORD_PREFIXES
    assert RECORD_SUBDIR_BY_PREFIX["PPK"] == "proof-packages"
    assert RECORD_SUBDIR_BY_PREFIX["FCL"] == "formal-claims"

    world = World(tmp_path / "worklist")
    _seed_formal_world(world)
    base_side = KnowledgeSide.from_snapshot("base", git_tree_snapshot(world.memory, "HEAD"))

    # Mutate both PPK-FV0001 and FCL-FV0001 in candidate; touched_record_items must ignore them.
    ppk_path = world.memory / record_path("proof_package", "PPK-FV0001", "ledger")
    ppk_doc = json.loads(ppk_path.read_text("utf-8"))
    ppk_doc["revision"] = 2
    ppk_doc["title"] = "Updated Ledger Proof Package"
    _write_json(ppk_path, ppk_doc)

    fcl_path = world.memory / record_path("formal_claim", "FCL-FV0001", "balance")
    fcl_doc = json.loads(fcl_path.read_text("utf-8"))
    fcl_doc["revision"] = 2
    fcl_doc["title"] = "Updated Claim Title"
    _write_json(fcl_path, fcl_doc)

    cand_side = KnowledgeSide.from_snapshot("cand", directory_snapshot(world.memory))
    items = touched_record_items(base_side, cand_side, owner="261222-TEST-L2")
    assert all(item["subject"] not in {"PPK-FV0001", "FCL-FV0001"} for item in items)

    # Directives recognize PPK- and FCL- for update_record, and reject unknown prefixes.
    tree_oid = subprocess.run(
        ["git", "-C", str(world.memory), "rev-parse", "HEAD^{tree}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    finding = ReviewFinding(
        findingId="F1",
        description="Update proof package and formal claim.",
        directives=(
            RepairDirective(action="update_record", target="PPK-FV0001", reason="Refresh run."),
            RepairDirective(action="update_record", target="FCL-FV0001", reason="Refresh digest."),
        ),
    )
    validate_memory_block_directives([finding], candidate_tree=tree_oid, memory_root=world.memory)

    bad_finding = ReviewFinding(
        findingId="F2",
        description="Unknown formal prefix.",
        directives=(
            RepairDirective(action="update_record", target="POB-FV0001", reason="Invalid prefix."),
        ),
    )
    with pytest.raises(DirectiveValidationError, match="not a canonical ID"):
        validate_memory_block_directives(
            [bad_finding], candidate_tree=tree_oid, memory_root=world.memory
        )


def test_formal_replay_round_trips_memory_only_and_keeps_reviewer_read_only(
    tmp_path: Path,
) -> None:
    validate_task_document_field_effects()
    assert TASK_DOCUMENT_FIELD_EFFECTS[ReviewRound]["formalReplay"] == (
        frozenset({TaskDocumentFieldEffect.EVIDENCE})
    )

    replay_payload: dict[str, Any] = {
        "confirmed": True,
        "runs": [
            {
                "packageId": "PPK-FV0001",
                "packageRevision": 1,
                "sourceClosureSha256": _CLOSURE_SHA,
                "emittedBendttSha256": _EMITTED_SHA,
                "resolutionId": "bend2-0.1.0-pinned",
                "outcome": "passed",
                "negativeControlPassed": True,
                "correspondenceReviewed": True,
                "evidenceRef": {"path": "notes/reports/reviewer-replay.md", "kind": "report"},
            }
        ],
    }

    # DurableRef guard applies inside FormalReplayRun.evidenceRef.
    bad_replay = json.loads(json.dumps(replay_payload))
    bad_replay["runs"][0]["evidenceRef"] = {"path": "/home/alice/secret.md"}
    with pytest.raises(ValidationError):
        FormalReplayAttestation.model_validate(bad_replay)

    # Absent formalReplay is omitted from ReviewRound JSON; code rounds refuse formalReplay.
    plain_round = ReviewRound(round=1, kind="memory", findingsRemain=False)
    assert "formalReplay" not in plain_round.model_dump(mode="json")
    with pytest.raises(ValidationError, match="memory-only"):
        ReviewRound(
            round=1,
            kind="code",
            findingsRemain=False,
            formalReplay=FormalReplayAttestation.model_validate(replay_payload),
        )
    assert "formalReplay" not in _route_payload(
        {
            "verdict": "pass",
            "verdictRef": "notes/r.md",
            "routes": [],
            "formalReplay": replay_payload,
        }
    )

    # Real MCP task_doc(record_review) with reviewKind="memory" round-trips formalReplay
    # while leaving the candidate memory repository 100% untouched.
    config, contract, leaf_path, _code, mem = _build_handoff_leaf(tmp_path)
    task_root = leaf_path.parent
    mem_tree_before = subprocess.run(
        ["git", "-C", str(mem), "rev-parse", "HEAD^{tree}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    mem_status_before = subprocess.run(
        ["git", "-C", str(mem), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    verdict_rel = "notes/reports/mem-review-r1.md"
    verdict_file = task_root / verdict_rel
    verdict_file.parent.mkdir(parents=True, exist_ok=True)
    verdict_file.write_text("# Memory review\n\nVerified formal replay.\n", encoding="utf-8")

    # Code review rejects formalReplay at review_history level.
    doc = read_task_doc(leaf_path)
    with pytest.raises(ReviewHistoryError, match="memory-only"):
        record_task_review(
            doc,
            {
                "reviewKind": "code",
                "verdict": "pass",
                "verdictRef": verdict_rel,
                "formalReplay": replay_payload,
            },
        )

    server = MCPServer("test")
    register_task_tools(server, config)

    async def _exercise_mcp() -> dict[str, Any]:
        async with Client(server) as client:
            beg = await client.call_tool(
                "task_doc",
                {
                    "repo_id": "agents-remember",
                    "operation": "begin_review",
                    "contract_path": str(contract.contract_path),
                    "slug": leaf_path.stem,
                    "review": {"reviewKind": "memory"},
                },
            )
            first_block = beg.content[0]
            assert isinstance(first_block, TextContent)
            beg_payload = json.loads(first_block.text)
            assert beg_payload["ok"], beg_payload

            rec = await client.call_tool(
                "task_doc",
                {
                    "repo_id": "agents-remember",
                    "operation": "record_review",
                    "contract_path": str(contract.contract_path),
                    "slug": leaf_path.stem,
                    "review": {
                        "reviewKind": "memory",
                        "verdict": "pass",
                        "verdictRef": verdict_rel,
                        "candidateTree": mem_tree_before,
                        "formalReplay": replay_payload,
                    },
                },
            )
            rec_block = rec.content[0]
            assert isinstance(rec_block, TextContent)
            return json.loads(rec_block.text)

    result = anyio.run(_exercise_mcp)
    assert result["ok"], result

    updated = read_task_doc(leaf_path)
    assert updated.memoryReviewState is not None
    stored_round = updated.memoryReviewState.recordedRounds[-1]
    assert stored_round.formalReplay is not None
    assert stored_round.formalReplay.confirmed is True
    assert len(stored_round.formalReplay.runs) == 1
    assert stored_round.formalReplay.runs[0].packageId == "PPK-FV0001"
    assert stored_round.formalReplay.runs[0].correspondenceReviewed is True

    # Memory repository stayed completely read-only.
    mem_tree_after = subprocess.run(
        ["git", "-C", str(mem), "rev-parse", "HEAD^{tree}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    mem_status_after = subprocess.run(
        ["git", "-C", str(mem), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert mem_tree_after == mem_tree_before
    assert mem_status_after == mem_status_before
