"""Acceptance tests for flat formal records (PPK-/FCL-), knowledge_write integration, and rules_formal."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from agents_remember.application.knowledge_writer import Owner, WriteRequest
from agents_remember.memory_quality.knowledge_validator import (
    CodePathSet,
    KnowledgeTree,
    validate_tree,
)
from agents_remember.memory_quality.knowledge_validator.context_builder import (
    build_validation_context,
)
from agents_remember.memory_quality.knowledge_validator.parsed import ParsedTree, RecordFile
from agents_remember.memory_quality.knowledge_validator.rules_formal import check_formal_packages
from agents_remember.models.knowledge_files import (
    FormalClaimRecord,
    Origin,
    ProofPackageRecord,
    canonical_text,
    parse_document,
    record_path,
)
from agents_remember.models.knowledge_files.formal import (
    FormalRunEvidence,
    FormalSourceFile,
    formal_bytes_sha256,
    formal_declaration_digest,
    validate_formal_source_path,
)
from knowledge_writer_test_support import LEAF_ID, TASK_ID, build_world
from pydantic import ValidationError
from writer_worklist_test_support import write_knowledge

OWNER = Owner(task=TASK_ID, kind="leaf", id=LEAF_ID)
_ORIGIN: dict[str, Any] = {"task": "261222-TEST", "leaf": "261222-TEST-L2"}
_SRC_MAIN = "knowledge/formal-sources/demo/main.bend"
_SRC_RAW_JSON = "knowledge/formal-sources/demo/vectors.json"
_MAIN_BYTES = b"def thm_main : Nat -> Nat = lambda x. x\n"
_RAW_JSON_BYTES = b'{  "raw" : [1, 2, 3], "not_canonical": true }\n'
_MAIN_SHA = formal_bytes_sha256(_MAIN_BYTES)
_RAW_JSON_SHA = formal_bytes_sha256(_RAW_JSON_BYTES)
_DECL_DIGEST = formal_declaration_digest("demo/thm_main", "Nat -> Nat")
_OTHER_DIGEST = formal_declaration_digest("demo/thm_aux", "Nat -> Nat")
_KERNEL_SHA = formal_bytes_sha256(b"bendtt-kernel-v1")
_EMITTED_SHA = formal_bytes_sha256(b"emitted-bendtt-ir")
_CLOSURE_SHA = formal_bytes_sha256(_MAIN_BYTES + _RAW_JSON_BYTES)


def _json_bytes(document: dict[str, Any]) -> bytes:
    return canonical_text(document).encode("utf-8")


def _base_files() -> dict[str, bytes]:
    inv = {
        "schema": "ar-invariant/v1",
        "id": "INV-AA11BB",
        "revision": 1,
        "origin": _ORIGIN,
        "statement": "State transitions preserve balance.",
        "applicability": "All ledger transitions.",
        "conditions": [],
        "exclusions": [],
        "supersedes": [],
        "admission": {
            "criteria": ["prevents_costly_mistake"],
            "justification": "Prevents ledger balance corruption.",
        },
    }
    fam = {
        "schema": "ar-family/v1",
        "id": "FAM-BB22CC",
        "revision": 1,
        "origin": _ORIGIN,
        "title": "Ledger conservation",
        "guarantee": "Total balance stays constant across transfers.",
        "members": ["INV-AA11BB"],
        "routes": ["pkg"],
        "admission": {
            "criteria": ["joint_guarantee"],
            "justification": "Joint balance guarantee across ledger modules.",
        },
    }
    asm = {
        "schema": "ar-assumption/v1",
        "id": "ASM-CC33DD",
        "revision": 1,
        "origin": _ORIGIN,
        "links": [],
        "proposition": "Amounts are non-negative integers.",
        "basis": "Validated at API ingress.",
    }
    sidecar = {
        "schema": "ar-onboarding-file/v1",
        "path": "pkg/ledger.py",
        "references": {},
        "realizes": [
            {
                "id": "RLZ-AA11BB",
                "invariant": "INV-AA11BB",
                "anchor": {
                    "locator": {"kind": "file"},
                    "blob": "a" * 40,
                    "content": _MAIN_SHA,
                },
                "role": "enforcement",
                "rationale": "Enforces ledger balance conservation.",
                "origin": {"leaf": "261222-TEST-L2"},
            }
        ],
    }
    return {
        "knowledge/layout.json": _json_bytes({"schema": "ar-memory-layout/v2", "conversion": "1"}),
        record_path("invariant", "INV-AA11BB", "balance"): _json_bytes(inv),
        record_path("family", "FAM-BB22CC", "ledger"): _json_bytes(fam),
        record_path("assumption", "ASM-CC33DD", "nonneg"): _json_bytes(asm),
        "onboarding/pkg/ledger.py.json": _json_bytes(sidecar),
        "onboarding/pkg/ledger.py.md": b"# Ledger\n",
        _SRC_MAIN: _MAIN_BYTES,
        _SRC_RAW_JSON: _RAW_JSON_BYTES,
    }


def _ppk_doc(record_id: str = "PPK-DD44EE", **overrides: Any) -> dict[str, Any]:
    with_run = bool(overrides.pop("with_run", True))
    checked = overrides.pop("checked", None)
    doc: dict[str, Any] = {
        "schema": "ar-proof-package/v1",
        "id": record_id,
        "revision": 1,
        "origin": _ORIGIN,
        "title": "Demo Bend2 package",
        "engine": "bend2",
        "toolchainResolutionId": "bend2-0.1.0-locked",
        "entrypoint": _SRC_MAIN,
        "sourceFiles": [
            {"path": _SRC_MAIN, "sha256": _MAIN_SHA},
            {"path": _SRC_RAW_JSON, "sha256": _RAW_JSON_SHA},
        ],
    }
    if with_run:
        doc["latestRun"] = {
            "outcome": "passed",
            "executedAt": "2026-12-22T16:00:00+00:00",
            "resolutionId": "bend2-0.1.0-locked",
            "sourceClosureSha256": _CLOSURE_SHA,
            "emittedBendttSha256": _EMITTED_SHA,
            "kernelBinarySha256": _KERNEL_SHA,
            "negativeControlPassed": True,
            "runnerRole": "curator",
            "checkedDeclarations": checked
            if checked is not None
            else [
                {
                    "name": "thm_main",
                    "emittedName": "demo/thm_main",
                    "declarationDigest": _DECL_DIGEST,
                },
                {
                    "name": "thm_aux",
                    "emittedName": "demo/thm_aux",
                    "declarationDigest": _OTHER_DIGEST,
                },
            ],
        }
    doc.update(overrides)
    return doc


def _fcl_doc(record_id: str = "FCL-EE55FF", **overrides: Any) -> dict[str, Any]:
    target_id = overrides.pop("target_id", "INV-AA11BB")
    doc: dict[str, Any] = {
        "schema": "ar-formal-claim/v1",
        "id": record_id,
        "revision": 1,
        "origin": _ORIGIN,
        "title": f"Formal claim {record_id}",
        "packageId": "PPK-DD44EE",
        "declarationName": "thm_main",
        "declarationDigest": _DECL_DIGEST,
        "covers": {
            "targetId": target_id,
            "targetRevision": 1,
            "clauseSummary": "Proves balance conservation on valid transfers.",
            "uncoveredClauses": ["External clock skew"],
        },
        "assumptions": ["ASM-CC33DD"],
        "codeScope": ["pkg/ledger.py"],
        "dependsOnClaims": [],
    }
    doc.update(overrides)
    return doc


def _code_tree() -> CodePathSet:
    return CodePathSet(label="code", paths=frozenset({"pkg/ledger.py"}))


def test_formal_record_schemas_round_trip_and_enforce_outcome_and_path_rules() -> None:
    ppk_doc = _ppk_doc()
    parsed_ppk = parse_document(ppk_doc)
    assert isinstance(parsed_ppk, ProofPackageRecord)
    assert canonical_text(parsed_ppk.to_document()) == canonical_text(ppk_doc)
    assert record_path("proof_package", "PPK-DD44EE", "demo") == (
        "knowledge/proof-packages/PPK-DD44EE-demo.json"
    )

    fcl_doc = _fcl_doc(
        exception={
            "authorizer": "developer",
            "task": "261222-TEST-L2",
            "reason": "Temporary exception pending arithmetic lemma.",
            "boundTargetRevision": 1,
            "boundCodeScopeBlobs": {"pkg/ledger.py": "a" * 40},
            "boundAssumptionRevisions": {"ASM-CC33DD": 1},
            "recordedAt": "2026-12-22T16:05:00+00:00",
        }
    )
    parsed_fcl = parse_document(fcl_doc)
    assert isinstance(parsed_fcl, FormalClaimRecord)
    assert canonical_text(parsed_fcl.to_document()) == canonical_text(fcl_doc)
    assert record_path("formal_claim", "FCL-EE55FF", "balance") == (
        "knowledge/formal-claims/FCL-EE55FF-balance.json"
    )

    # FormalRunEvidence must use outcome, never status.
    bad_run = dict(ppk_doc["latestRun"])
    bad_run["status"] = "passed"
    with pytest.raises(ValidationError):
        FormalRunEvidence.model_validate(bad_run)

    # ProofPackageRecord and FormalClaimRecord only allow status="retired", never legacy state words.
    for bad_status in ("proposed", "accepted"):
        with pytest.raises(ValidationError):
            parse_document(_ppk_doc(status=bad_status))
        with pytest.raises(ValidationError):
            parse_document(_fcl_doc(status=bad_status))

    # Self-dependency is refused at schema level.
    with pytest.raises(ValidationError, match="depend on itself"):
        parse_document(_fcl_doc("FCL-EE55FF", dependsOnClaims=["FCL-EE55FF"]))


@pytest.mark.parametrize(
    "bad_path",
    [
        "knowledge/formal-sources/../invariants/INV-AA11BB.json",
        "knowledge/formal-sources/./main.bend",
        "knowledge/formal-sources/",
        "knowledge/invariants/main.bend",
        "/etc/passwd",
        "~/proof.bend",
        "C:/proof.bend",
        "knowledge\\formal-sources\\main.bend",
    ],
)
def test_formal_source_path_rejects_traversal_and_outside_paths(bad_path: str) -> None:
    with pytest.raises(ValueError):
        validate_formal_source_path(bad_path)
    with pytest.raises(ValidationError):
        FormalSourceFile.model_validate({"path": bad_path, "sha256": _MAIN_SHA})


def test_rules_formal_accepts_valid_package_and_claim_graph() -> None:
    files = _base_files()
    files[record_path("proof_package", "PPK-DD44EE", "demo")] = _json_bytes(_ppk_doc())
    files[record_path("formal_claim", "FCL-EE55FF", "main")] = _json_bytes(
        _fcl_doc("FCL-EE55FF", declarationName="thm_main", declarationDigest=_DECL_DIGEST)
    )
    files[record_path("formal_claim", "FCL-FF66GG", "aux")] = _json_bytes(
        _fcl_doc(
            "FCL-FF66GG",
            declarationName="thm_aux",
            declarationDigest=_OTHER_DIGEST,
            target_id="FAM-BB22CC",
            dependsOnClaims=["FCL-EE55FF"],
        )
    )
    report = validate_tree(KnowledgeTree("cand", files), code=_code_tree())
    assert report.ok, report.violations

    # Deleting a PPK- or FCL- relative to a base tree is refused (status: retired only).
    base_tree = KnowledgeTree("base", dict(files))
    deleted = dict(files)
    del deleted[record_path("formal_claim", "FCL-EE55FF", "main")]
    del_report = validate_tree(
        KnowledgeTree("deleted", deleted), bases=(base_tree,), code=_code_tree()
    )
    assert not del_report.ok
    assert any(
        v.rule == "R27.4-record-kept" and "FCL-EE55FF" in v.message for v in del_report.violations
    )


def test_rules_formal_rejects_missing_tampered_unlisted_and_traversal_sources() -> None:
    # 1. Missing source file
    missing_files = _base_files()
    del missing_files[_SRC_RAW_JSON]
    missing_files[record_path("proof_package", "PPK-DD44EE", "demo")] = _json_bytes(_ppk_doc())
    report = validate_tree(KnowledgeTree("missing", missing_files), code=_code_tree())
    assert not report.ok
    assert any(
        v.rule == "FV2.1-package-sources" and "missing" in v.message for v in report.violations
    )

    # 2. Tampered SHA-256 byte
    tampered_files = _base_files()
    tampered_files[_SRC_MAIN] = _MAIN_BYTES + b" "
    tampered_files[record_path("proof_package", "PPK-DD44EE", "demo")] = _json_bytes(_ppk_doc())
    report = validate_tree(KnowledgeTree("tampered", tampered_files), code=_code_tree())
    assert not report.ok
    assert any(
        v.rule == "FV2.1-package-sources" and "SHA-256 mismatch" in v.message
        for v in report.violations
    )

    # 3. Entrypoint absent from sourceFiles
    unlisted_files = _base_files()
    unlisted_files[record_path("proof_package", "PPK-DD44EE", "demo")] = _json_bytes(
        _ppk_doc(
            entrypoint=_SRC_MAIN,
            sourceFiles=[{"path": _SRC_RAW_JSON, "sha256": _RAW_JSON_SHA}],
        )
    )
    report = validate_tree(KnowledgeTree("unlisted", unlisted_files), code=_code_tree())
    assert not report.ok
    assert any(
        v.rule == "FV2.1-package-sources" and "not listed in sourceFiles" in v.message
        for v in report.violations
    )

    # 4. Path traversal rejected in validate_tree and directly in check_formal_packages
    traversal_files = _base_files()
    bad_pkg = _ppk_doc()
    bad_pkg["entrypoint"] = "knowledge/formal-sources/../invariants/INV-AA11BB.json"
    bad_pkg["sourceFiles"] = [
        {"path": "knowledge/formal-sources/../invariants/INV-AA11BB.json", "sha256": _MAIN_SHA}
    ]
    traversal_files[record_path("proof_package", "PPK-DD44EE", "demo")] = _json_bytes(bad_pkg)
    report = validate_tree(KnowledgeTree("traversal", traversal_files), code=_code_tree())
    assert not report.ok
    assert any(v.rule == "R22.1-shape" for v in report.violations)

    constructed = ProofPackageRecord.model_construct(
        id="PPK-DD44EE",
        origin=Origin(task="261222-TEST", leaf="261222-TEST-L2"),
        revision=1,
        title="Bad",
        engine="bend2",
        toolchainResolutionId="r1",
        entrypoint="knowledge/formal-sources/../escape.bend",
        sourceFiles=(
            FormalSourceFile.model_construct(
                path="knowledge/formal-sources/../escape.bend", sha256=_MAIN_SHA
            ),
        ),
    )
    ctx = build_validation_context(KnowledgeTree("cand", _base_files()), code=_code_tree())

    patched_ctx = ctx.__class__(
        candidate=ctx.candidate,
        parsed=ParsedTree(
            records=(
                *ctx.parsed.records,
                RecordFile(
                    "knowledge/proof-packages/PPK-DD44EE-bad.json", "proof_package", constructed
                ),
            )
        ),
        code=ctx.code,
    )
    direct_findings = list(check_formal_packages(patched_ctx))
    assert any(".." in f.message for f in direct_findings)


def test_rules_formal_rejects_missing_targets_cycles_duplicates_and_digest_mismatches() -> None:
    # Missing INV / FAM / ASM / PPK / FCL
    files = _base_files()
    files[record_path("proof_package", "PPK-DD44EE", "demo")] = _json_bytes(_ppk_doc())
    files[record_path("formal_claim", "FCL-EE55FF", "bad-inv")] = _json_bytes(
        _fcl_doc(
            "FCL-EE55FF",
            packageId="PPK-999999",
            target_id="INV-999999",
            assumptions=["ASM-999999"],
            dependsOnClaims=["FCL-999999"],
        )
    )
    files[record_path("formal_claim", "FCL-FF66GG", "bad-fam")] = _json_bytes(
        _fcl_doc(
            "FCL-FF66GG",
            declarationName="thm_aux",
            declarationDigest=_OTHER_DIGEST,
            target_id="FAM-999999",
        )
    )
    report = validate_tree(KnowledgeTree("missing-targets", files), code=_code_tree())
    target_msgs = [v.message for v in report.violations if v.rule == "FV2.2-claim-targets"]
    assert any("PPK-999999" in m for m in target_msgs)
    assert any("INV-999999" in m for m in target_msgs)
    assert any("FAM-999999" in m for m in target_msgs)
    assert any("ASM-999999" in m for m in target_msgs)
    assert any("FCL-999999" in m for m in target_msgs)

    # Cyclic dependsOnClaims (2-node cycle)
    cyc_files = _base_files()
    cyc_files[record_path("proof_package", "PPK-DD44EE", "demo")] = _json_bytes(_ppk_doc())
    cyc_files[record_path("formal_claim", "FCL-EE55FF", "a")] = _json_bytes(
        _fcl_doc(
            "FCL-EE55FF",
            declarationName="thm_main",
            declarationDigest=_DECL_DIGEST,
            dependsOnClaims=["FCL-FF66GG"],
        )
    )
    cyc_files[record_path("formal_claim", "FCL-FF66GG", "b")] = _json_bytes(
        _fcl_doc(
            "FCL-FF66GG",
            declarationName="thm_aux",
            declarationDigest=_OTHER_DIGEST,
            dependsOnClaims=["FCL-EE55FF"],
        )
    )
    report = validate_tree(KnowledgeTree("cyclic", cyc_files), code=_code_tree())
    assert any(
        v.rule == "FV2.3-claim-cycles" and "FCL-EE55FF -> FCL-FF66GG -> FCL-EE55FF" in v.message
        for v in report.violations
    )

    # Duplicate declarationName across live claims is refused; retired claim does not collide
    dup_files = _base_files()
    dup_files[record_path("proof_package", "PPK-DD44EE", "demo")] = _json_bytes(_ppk_doc())
    dup_files[record_path("formal_claim", "FCL-EE55FF", "one")] = _json_bytes(
        _fcl_doc("FCL-EE55FF", declarationName="thm_main", declarationDigest=_DECL_DIGEST)
    )
    dup_files[record_path("formal_claim", "FCL-FF66GG", "two")] = _json_bytes(
        _fcl_doc("FCL-FF66GG", declarationName="thm_main", declarationDigest=_DECL_DIGEST)
    )
    report = validate_tree(KnowledgeTree("dup", dup_files), code=_code_tree())
    assert any(v.rule == "FV2.4-unique-declaration" for v in report.violations)

    dup_files[record_path("formal_claim", "FCL-FF66GG", "two")] = _json_bytes(
        _fcl_doc(
            "FCL-FF66GG",
            declarationName="thm_main",
            declarationDigest=formal_bytes_sha256(b"retired-old-digest"),
            status="retired",
        )
    )
    report = validate_tree(KnowledgeTree("dup-retired-ok", dup_files), code=_code_tree())
    assert report.ok, report.violations

    # Mismatched declarationDigest or absent declarationName vs PPK-.latestRun.checkedDeclarations
    mismatch_files = _base_files()
    mismatch_files[record_path("proof_package", "PPK-DD44EE", "demo")] = _json_bytes(_ppk_doc())
    mismatch_files[record_path("formal_claim", "FCL-EE55FF", "wrong-digest")] = _json_bytes(
        _fcl_doc(
            "FCL-EE55FF",
            declarationName="thm_main",
            declarationDigest=formal_bytes_sha256(b"stale-digest"),
        )
    )
    mismatch_files[record_path("formal_claim", "FCL-FF66GG", "missing-decl")] = _json_bytes(
        _fcl_doc("FCL-FF66GG", declarationName="thm_missing", declarationDigest=_OTHER_DIGEST)
    )
    report = validate_tree(KnowledgeTree("mismatch", mismatch_files), code=_code_tree())
    digest_msgs = [v.message for v in report.violations if v.rule == "FV2.5-declaration-digest"]
    assert any("disagrees" in m for m in digest_msgs)
    assert any("absent from PPK-DD44EE.latestRun.checkedDeclarations" in m for m in digest_msgs)


def test_knowledge_write_authors_stamps_updates_and_validates_formal_records(
    tmp_path: Path,
) -> None:
    world = build_world(tmp_path)
    src_path = world.memory / _SRC_MAIN
    src_path.parent.mkdir(parents=True, exist_ok=True)
    src_path.write_bytes(_MAIN_BYTES)

    # First create an invariant + assumption, plus a PPK + FCL referencing them via handoff handles.
    handoff: dict[str, Any] = {
        "records": [
            {
                "key": "inv1",
                "kind": "invariant",
                "slug": "balance",
                "fields": {
                    "title": "Balance conservation",
                    "statement": "State transitions preserve balance.",
                    "applicability": "All transitions.",
                    "conditions": [],
                    "exclusions": [],
                    "supersedes": [],
                    "admission": {
                        "criteria": ["prevents_costly_mistake"],
                        "justification": "Prevents ledger balance corruption.",
                    },
                },
            },
            {
                "key": "asm1",
                "kind": "assumption",
                "slug": "nonneg",
                "fields": {
                    "links": [],
                    "proposition": "Amounts are non-negative.",
                    "basis": "Validated at ingress.",
                },
            },
            {
                "key": "pkg1",
                "kind": "proof_package",
                "slug": "demo-pkg",
                "fields": {
                    "title": "Demo package",
                    "engine": "bend2",
                    "toolchainResolutionId": "bend2-0.1.0-locked",
                    "entrypoint": _SRC_MAIN,
                    "sourceFiles": [{"path": _SRC_MAIN, "sha256": _MAIN_SHA}],
                    "latestRun": {
                        "outcome": "passed",
                        "executedAt": "2026-12-22T16:00:00+00:00",
                        "resolutionId": "bend2-0.1.0-locked",
                        "sourceClosureSha256": _MAIN_SHA,
                        "emittedBendttSha256": _EMITTED_SHA,
                        "kernelBinarySha256": _KERNEL_SHA,
                        "negativeControlPassed": True,
                        "runnerRole": "curator",
                        "checkedDeclarations": [
                            {
                                "name": "thm_main",
                                "emittedName": "demo/thm_main",
                                "declarationDigest": _DECL_DIGEST,
                            }
                        ],
                    },
                },
            },
            {
                "key": "clm1",
                "kind": "formal_claim",
                "slug": "demo-claim",
                "fields": {
                    "title": "Demo claim",
                    "packageId": "handoff:pkg1",
                    "declarationName": "thm_main",
                    "declarationDigest": _DECL_DIGEST,
                    "covers": {
                        "targetId": "handoff:inv1",
                        "targetRevision": 1,
                        "clauseSummary": "Proves balance conservation.",
                        "uncoveredClauses": [],
                    },
                    "assumptions": ["handoff:asm1"],
                    "codeScope": ["pkg/a.py"],
                    "dependsOnClaims": [],
                },
            },
        ]
    }
    report = write_knowledge(
        WriteRequest(
            memory_root=world.memory,
            code_root=world.code,
            owner=OWNER,
            handoff_path="handoff.json",
            document=handoff,
            commit=True,
        )
    )
    assert report.state == "written", report.render()
    by_kind = {rec.kind: rec for rec in report.records}
    ppk_out = by_kind["proof_package"]
    fcl_out = by_kind["formal_claim"]
    assert ppk_out.id.startswith("PPK-")
    assert fcl_out.id.startswith("FCL-")
    assert ppk_out.path.startswith("knowledge/proof-packages/PPK-")
    assert fcl_out.path.startswith("knowledge/formal-claims/FCL-")

    ppk_parsed = parse_document(
        parse_document_text_json((world.memory / ppk_out.path).read_text("utf-8"))
    )
    fcl_parsed = parse_document(
        parse_document_text_json((world.memory / fcl_out.path).read_text("utf-8"))
    )
    assert isinstance(ppk_parsed, ProofPackageRecord)
    assert isinstance(fcl_parsed, FormalClaimRecord)
    assert ppk_parsed.writer is not None
    assert fcl_parsed.writer is not None
    assert fcl_parsed.packageId == ppk_out.id

    # Typed state words are refused by knowledge_write on formal records.
    bad_state = write_knowledge(
        WriteRequest(
            memory_root=world.memory,
            code_root=world.code,
            owner=OWNER,
            handoff_path="bad-state.json",
            document={
                "records": [
                    {
                        "key": "clm-bad",
                        "kind": "formal_claim",
                        "id": fcl_out.id,
                        "fields": {"status": "proposed"},
                    }
                ]
            },
            commit=True,
        )
    )
    assert bad_state.refused
    assert any("proposed" in p.message for p in bad_state.problems)

    # Atomic rejection when source SHA-256 does not match bytes on disk.
    bad_sha = write_knowledge(
        WriteRequest(
            memory_root=world.memory,
            code_root=world.code,
            owner=OWNER,
            handoff_path="bad-sha.json",
            document={
                "records": [
                    {
                        "key": "pkg-bad",
                        "kind": "proof_package",
                        "id": ppk_out.id,
                        "fields": {
                            "sourceFiles": [
                                {"path": _SRC_MAIN, "sha256": formal_bytes_sha256(b"wrong")}
                            ]
                        },
                    }
                ]
            },
            commit=True,
        )
    )
    assert bad_sha.refused
    assert any(v.rule == "FV2.1-package-sources" for v in bad_sha.violations)
    # Original valid file stayed untouched.
    assert (world.memory / ppk_out.path).read_text("utf-8") == canonical_text(
        ppk_parsed.to_document()
    )

    # Retiring a formal claim via status="retired" succeeds and preserves revision in the same leaf.
    retired = write_knowledge(
        WriteRequest(
            memory_root=world.memory,
            code_root=world.code,
            owner=OWNER,
            handoff_path="retire.json",
            document={
                "records": [
                    {
                        "key": "clm-retire",
                        "kind": "formal_claim",
                        "id": fcl_out.id,
                        "fields": {"status": "retired"},
                    }
                ]
            },
            commit=True,
        )
    )
    assert retired.state == "written", retired.render()
    retired_parsed = parse_document(
        parse_document_text_json((world.memory / fcl_out.path).read_text("utf-8"))
    )
    assert isinstance(retired_parsed, FormalClaimRecord)
    assert retired_parsed.status == "retired"
    assert retired_parsed.revision == 1


def parse_document_text_json(text: str) -> dict[str, Any]:
    raw = json.loads(text)
    assert isinstance(raw, dict)
    return raw
