"""Parity, 6-trigger, removed-edge, incomplete, and narrow-query tests for dual FormalGraphViews."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from agents_remember.application.verification_impact import (
    CodeBlobLookupError,
    FormalImpactOptions,
    SqliteFormalGraphView,
    TreeFormalGraphView,
    analyze_formal_impact,
    analyze_formal_paths_impact,
)
from agents_remember.errors import VerificationError
from agents_remember.memory.knowledge_index import KnowledgeIndex, build_index
from agents_remember.memory.knowledge_index.tree import directory_snapshot
from agents_remember.memory_quality.knowledge_validator.trees import knowledge_tree_from_directory
from agents_remember.memory_quality.verification.manifest import load_toolchain_manifest
from agents_remember.models.knowledge_files import canonical_text, record_path
from agents_remember.models.knowledge_files.assumptions import (
    assertion_targets_from_links,
    compute_assertion_digest,
)
from agents_remember.models.knowledge_files.formal import (
    formal_bytes_sha256,
    formal_declaration_digest,
)
from agents_remember.models.knowledge_files.records import AssumptionRecord
from agents_remember.models.verification.manifest import (
    ToolchainManifest,
    formal_source_closure_sha256,
)

_ORIGIN: dict[str, Any] = {"task": "261222-FV3", "leaf": "261222-FV3-L4"}
_MANIFEST: ToolchainManifest = load_toolchain_manifest()
_RES_ID = _MANIFEST.resolutionId
_KERNEL_SHA = formal_bytes_sha256(b"bendtt-kernel-v1")
_EMIT_UP_V1 = formal_bytes_sha256(b"emitted-up-v1")
_EMIT_UP_V2 = formal_bytes_sha256(b"emitted-up-v2-helper-body-changed")
_EMIT_MID_V1 = formal_bytes_sha256(b"emitted-mid-v1")
_EMIT_DOWN_V1 = formal_bytes_sha256(b"emitted-down-v1")
_DECL_UP = formal_declaration_digest("up/thm_up", "Nat -> Nat")
_DECL_FAM = formal_declaration_digest("up/thm_fam", "Nat -> Nat")
_DECL_MID = formal_declaration_digest("mid/thm_mid", "Nat -> Nat")
_DECL_DOWN = formal_declaration_digest("down/thm_down", "Nat -> Nat")
_BLOB_A_V1 = "a" * 40
_BLOB_A_V2 = "b" * 40
_BLOB_ANCHOR = "c" * 40
_ANCHOR_CONTENT_SHA = formal_bytes_sha256(b"def anchor_impl(): pass\n")


def _write_json(root: Path, rel: str, doc: dict[str, Any]) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(canonical_text(doc), encoding="utf-8")


def _write_bytes(root: Path, rel: str, raw: bytes) -> str:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    return formal_bytes_sha256(raw)


def _layout(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    if not (root / ".git").exists():
        subprocess.run(
            ["git", "init", "-q", "-b", "main"],
            cwd=root,
            check=True,
            capture_output=True,
            env={
                "PATH": "/usr/bin:/bin:/usr/local/bin",
                "HOME": str(root),
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )
    _write_json(
        root,
        "knowledge/layout.json",
        {"schema": "ar-memory-layout/v2", "conversion": "v2"},
    )


def _sidecar(root: Path, code_path: str, inv_id: str, entry_id: str) -> None:
    _write_json(
        root,
        f"onboarding/{code_path}.json",
        {
            "schema": "ar-onboarding-file/v1",
            "path": code_path,
            "references": {},
            "realizes": [
                {
                    "id": entry_id,
                    "invariant": inv_id,
                    "anchor": {
                        "locator": {"kind": "file"},
                        "blob": _BLOB_ANCHOR,
                        "content": _ANCHOR_CONTENT_SHA,
                    },
                    "role": "primary-authority",
                    "rationale": "Realizes guarantee.",
                }
            ],
        },
    )
    md = root / f"onboarding/{code_path}.md"
    md.write_text(f"# {code_path}\n", encoding="utf-8")


@dataclass(frozen=True)
class _PkgSpec:
    pkg_id: str
    src_rel: str
    src_sha: str
    emitted_sha: str
    decls: tuple[tuple[str, str, str], ...]
    resolution_id: str = _RES_ID
    run_resolution_id: str | None = None
    executed_at: str = "2026-12-22T10:00:00+00:00"
    outcome: str = "passed"
    negative_control: bool = True
    closure_override: str | None = None
    include_run: bool = True
    revision: int = 1


def _package_doc(spec: _PkgSpec) -> dict[str, Any]:
    closure = spec.closure_override or formal_source_closure_sha256(
        spec.src_rel, [(spec.src_rel, spec.src_sha)]
    )
    doc: dict[str, Any] = {
        "schema": "ar-proof-package/v1",
        "id": spec.pkg_id,
        "revision": spec.revision,
        "origin": _ORIGIN,
        "title": f"Package {spec.pkg_id}",
        "engine": "bend2",
        "toolchainResolutionId": spec.resolution_id,
        "entrypoint": spec.src_rel,
        "sourceFiles": [{"path": spec.src_rel, "sha256": spec.src_sha}],
    }
    if spec.include_run:
        doc["latestRun"] = {
            "outcome": spec.outcome,
            "executedAt": spec.executed_at,
            "resolutionId": spec.run_resolution_id or spec.resolution_id,
            "sourceClosureSha256": closure,
            "emittedBendttSha256": spec.emitted_sha,
            "kernelBinarySha256": _KERNEL_SHA,
            "negativeControlPassed": spec.negative_control,
            "runnerRole": "curator",
            "checkedDeclarations": [
                {"name": name, "emittedName": emitted, "declarationDigest": digest}
                for name, emitted, digest in spec.decls
            ],
        }
    return doc


@dataclass(frozen=True)
class _ChainOpts:
    inv_rev: int = 1
    inv_statement: str = "Balance never turns negative."
    asm_rev: int = 1
    asm_proposition: str = "Inputs are validated non-negative."
    asm_stance: str | None = "accepted"
    asm_code_link: str = "src/validator.py"
    up_bytes: bytes = b"def helper : Nat -> Nat = lambda x. x\ndef thm_up : Nat -> Nat = helper\n"
    up_emitted: str = _EMIT_UP_V1
    up_executed_at: str = "2026-12-22T10:00:00+00:00"
    mid_executed_at: str = "2026-12-22T10:00:00+00:00"
    down_executed_at: str = "2026-12-22T10:00:00+00:00"
    up_resolution: str = _RES_ID
    up_run_resolution: str | None = None
    up_closure_override: str | None = None
    up_code_scope: tuple[str, ...] | None = None
    up_assumptions: tuple[str, ...] | None = None
    mid_depends: tuple[str, ...] | None = None
    include_anchor: bool = True
    up_exception: dict[str, Any] | None = None


def _seed_chain(root: Path, opts: _ChainOpts | None = None) -> None:
    cfg = _ChainOpts() if opts is None else opts
    _layout(root)
    _write_json(
        root,
        record_path("invariant", "INV-FV0401", "balance"),
        {
            "schema": "ar-invariant/v1",
            "id": "INV-FV0401",
            "revision": cfg.inv_rev,
            "origin": _ORIGIN,
            "statement": cfg.inv_statement,
            "applicability": "All ledger calls.",
            "conditions": [],
            "exclusions": [],
            "supersedes": [],
            "admission": {
                "criteria": ["prevents_costly_mistake"],
                "justification": "Prevents negative balance.",
            },
        },
    )
    _write_json(
        root,
        record_path("family", "FAM-FV0401", "ledger"),
        {
            "schema": "ar-family/v1",
            "id": "FAM-FV0401",
            "revision": 1,
            "origin": _ORIGIN,
            "title": "Ledger Family",
            "guarantee": "Conserves non-negative balances.",
            "members": ["INV-FV0401"],
            "routes": ["src"],
            "admission": {
                "criteria": ["joint_guarantee"],
                "justification": "Shared balance rule.",
            },
        },
    )
    if cfg.include_anchor:
        _sidecar(root, "src/anchor_impl.py", "INV-FV0401", "RLZ-FV0401")

    asm_doc: dict[str, Any] = {
        "schema": "ar-assumption/v1",
        "id": "ASM-FV0401",
        "revision": cfg.asm_rev,
        "origin": _ORIGIN,
        "links": [
            {
                "relation": "conditions",
                "target": {
                    "path": cfg.asm_code_link,
                    "locator": {"kind": "file"},
                    "blob": _BLOB_ANCHOR,
                    "content": _ANCHOR_CONTENT_SHA,
                },
            }
        ],
        "proposition": cfg.asm_proposition,
        "basis": "Validated at API edge.",
    }
    parsed_asm = AssumptionRecord.model_validate(asm_doc)
    digest = compute_assertion_digest(
        parsed_asm.proposition,
        parsed_asm.basis,
        assertion_targets_from_links(parsed_asm.links),
    )
    if cfg.asm_stance is not None:
        asm_doc["assessments"] = [
            {
                "role": "reviewer",
                "task": "261222-FV3-L4",
                "stance": cfg.asm_stance,
                "reason": f"Assessed as {cfg.asm_stance}.",
                "assessedAssertionDigest": digest,
            }
        ]
    _write_json(root, record_path("assumption", "ASM-FV0401", "nonneg"), asm_doc)

    src_up = "knowledge/formal-sources/up/spec.bend"
    src_mid = "knowledge/formal-sources/mid/spec.bend"
    src_down = "knowledge/formal-sources/down/spec.bend"
    sha_up = _write_bytes(root, src_up, cfg.up_bytes)
    sha_mid = _write_bytes(root, src_mid, b"def thm_mid : Nat -> Nat = lambda x. x\n")
    sha_down = _write_bytes(root, src_down, b"def thm_down : Nat -> Nat = lambda x. x\n")

    _write_json(
        root,
        record_path("proof_package", "PPK-FV0401", "up"),
        _package_doc(
            _PkgSpec(
                pkg_id="PPK-FV0401",
                src_rel=src_up,
                src_sha=sha_up,
                emitted_sha=cfg.up_emitted,
                decls=(
                    ("thm_up", "up/thm_up", _DECL_UP),
                    ("thm_fam", "up/thm_fam", _DECL_FAM),
                ),
                resolution_id=cfg.up_resolution,
                run_resolution_id=cfg.up_run_resolution,
                executed_at=cfg.up_executed_at,
                closure_override=cfg.up_closure_override,
            )
        ),
    )
    _write_json(
        root,
        record_path("proof_package", "PPK-FV0402", "mid"),
        _package_doc(
            _PkgSpec(
                pkg_id="PPK-FV0402",
                src_rel=src_mid,
                src_sha=sha_mid,
                emitted_sha=_EMIT_MID_V1,
                decls=(("thm_mid", "mid/thm_mid", _DECL_MID),),
                executed_at=cfg.mid_executed_at,
            )
        ),
    )
    _write_json(
        root,
        record_path("proof_package", "PPK-FV0403", "down"),
        _package_doc(
            _PkgSpec(
                pkg_id="PPK-FV0403",
                src_rel=src_down,
                src_sha=sha_down,
                emitted_sha=_EMIT_DOWN_V1,
                decls=(("thm_down", "down/thm_down", _DECL_DOWN),),
                executed_at=cfg.down_executed_at,
            )
        ),
    )

    fcl_up: dict[str, Any] = {
        "schema": "ar-formal-claim/v1",
        "id": "FCL-FV0401",
        "revision": 1,
        "origin": _ORIGIN,
        "title": "Upstream balance claim",
        "packageId": "PPK-FV0401",
        "declarationName": "thm_up",
        "declarationDigest": _DECL_UP,
        "covers": {
            "targetId": "INV-FV0401",
            "targetRevision": 1,
            "clauseSummary": "Covers balance conservation.",
        },
        "assumptions": ["ASM-FV0401"] if cfg.up_assumptions is None else list(cfg.up_assumptions),
        "codeScope": ["src/core.py"] if cfg.up_code_scope is None else list(cfg.up_code_scope),
        "dependsOnClaims": [],
    }
    if cfg.up_exception is not None:
        fcl_up["exception"] = cfg.up_exception
    _write_json(root, record_path("formal_claim", "FCL-FV0401", "up"), fcl_up)

    _write_json(
        root,
        record_path("formal_claim", "FCL-FV0404", "fam"),
        {
            "schema": "ar-formal-claim/v1",
            "id": "FCL-FV0404",
            "revision": 1,
            "origin": _ORIGIN,
            "title": "Family balance claim",
            "packageId": "PPK-FV0401",
            "declarationName": "thm_fam",
            "declarationDigest": _DECL_FAM,
            "covers": {
                "targetId": "FAM-FV0401",
                "targetRevision": 1,
                "clauseSummary": "Covers ledger family.",
            },
            "assumptions": [],
            "codeScope": [],
            "dependsOnClaims": [],
        },
    )
    _write_json(
        root,
        record_path("formal_claim", "FCL-FV0402", "mid"),
        {
            "schema": "ar-formal-claim/v1",
            "id": "FCL-FV0402",
            "revision": 1,
            "origin": _ORIGIN,
            "title": "Mid downstream claim",
            "packageId": "PPK-FV0402",
            "declarationName": "thm_mid",
            "declarationDigest": _DECL_MID,
            "covers": {
                "targetId": "INV-FV0401",
                "targetRevision": 1,
                "clauseSummary": "Builds on upstream balance claim.",
            },
            "assumptions": [],
            "codeScope": [],
            "dependsOnClaims": (
                ["FCL-FV0401"] if cfg.mid_depends is None else list(cfg.mid_depends)
            ),
        },
    )
    _write_json(
        root,
        record_path("formal_claim", "FCL-FV0403", "down"),
        {
            "schema": "ar-formal-claim/v1",
            "id": "FCL-FV0403",
            "revision": 1,
            "origin": _ORIGIN,
            "title": "Leaf downstream claim",
            "packageId": "PPK-FV0403",
            "declarationName": "thm_down",
            "declarationDigest": _DECL_DOWN,
            "covers": {
                "targetId": "INV-FV0401",
                "targetRevision": 1,
                "clauseSummary": "Transitively builds on mid claim.",
            },
            "assumptions": [],
            "codeScope": [],
            "dependsOnClaims": ["FCL-FV0402"],
        },
    )


def _dual_analyze(
    tmp_path: Path,
    base_dir: Path,
    cand_dir: Path,
    *,
    changed_paths: tuple[str, ...] = (),
    code_blobs: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run analyze_formal_impact on BOTH Tree and SQLite views and assert exact parity."""

    tree_base = TreeFormalGraphView.from_tree(knowledge_tree_from_directory(base_dir))
    tree_cand = TreeFormalGraphView.from_tree(knowledge_tree_from_directory(cand_dir))

    base_db = tmp_path / f"base-{base_dir.name}.sqlite"
    cand_db = tmp_path / f"cand-{cand_dir.name}.sqlite"
    base_db.unlink(missing_ok=True)
    cand_db.unlink(missing_ok=True)
    build_index(directory_snapshot(base_dir), base_db)
    build_index(directory_snapshot(cand_dir), cand_db)

    opts = FormalImpactOptions(manifest=_MANIFEST, candidate_code_blobs=code_blobs)
    tree_report = analyze_formal_impact(
        base=tree_base, candidate=tree_cand, changed_code_paths=changed_paths, options=opts
    )
    with KnowledgeIndex(base_db) as idx_base, KnowledgeIndex(cand_db) as idx_cand:
        sql_base = SqliteFormalGraphView.from_directory(idx_base, base_dir)
        sql_cand = SqliteFormalGraphView.from_directory(idx_cand, cand_dir)
        sql_report = analyze_formal_impact(
            base=sql_base, candidate=sql_cand, changed_code_paths=changed_paths, options=opts
        )

    assert tree_report.model_dump() == sql_report.model_dump()
    return tree_report.model_dump()


def _by_claim(report_doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["claimId"]: item for item in report_doc["claims"]}


def test_tree_and_sqlite_views_identical_across_code_guarantee_and_assumption_triggers(
    tmp_path: Path,
) -> None:
    base = tmp_path / "base"
    _seed_chain(base)

    clean_cand = tmp_path / "clean"
    _seed_chain(clean_cand)
    clean = _dual_analyze(tmp_path, base, clean_cand)
    assert clean["state"] == "complete"
    assert clean["affectedClaimIds"] == ()
    assert all(c["status"] == "verified" for c in clean["claims"])

    # Trigger 1a: codeScope changed.
    t1a = _dual_analyze(tmp_path, base, clean_cand, changed_paths=("src/core.py",))
    by_id = _by_claim(t1a)
    assert by_id["FCL-FV0401"]["status"] == "stale"
    assert any(h["trigger"] == "code_or_anchor_changed" for h in by_id["FCL-FV0401"]["triggers"])
    assert by_id["FCL-FV0402"]["status"] == "stale"
    assert by_id["FCL-FV0403"]["status"] == "stale"

    # Trigger 1b: realization anchor of INV-FV0401 changed (hits both INV and FAM claims).
    t1b = _dual_analyze(tmp_path, base, clean_cand, changed_paths=("src/anchor_impl.py",))
    by_id = _by_claim(t1b)
    assert by_id["FCL-FV0401"]["status"] == "stale"
    assert by_id["FCL-FV0404"]["status"] == "stale"
    assert any(h["trigger"] == "code_or_anchor_changed" for h in by_id["FCL-FV0404"]["triggers"])

    # Trigger 2: guarantee revised.
    t2_cand = tmp_path / "t2"
    _seed_chain(t2_cand, _ChainOpts(inv_rev=2, inv_statement="Balance is strictly positive."))
    by_id = _by_claim(_dual_analyze(tmp_path, base, t2_cand))
    assert by_id["FCL-FV0401"]["status"] == "stale"
    assert any(h["trigger"] == "guarantee_revised" for h in by_id["FCL-FV0401"]["triggers"])

    # Trigger 3a: assumption revised while .bend still checks and passes!
    t3a_cand = tmp_path / "t3a"
    _seed_chain(
        t3a_cand, _ChainOpts(asm_rev=2, asm_proposition="Inputs may be negative on refunds.")
    )
    by_id = _by_claim(_dual_analyze(tmp_path, base, t3a_cand))
    assert by_id["FCL-FV0401"]["status"] == "stale"
    assert any(h["trigger"] == "assumption_changed" for h in by_id["FCL-FV0401"]["triggers"])

    # Trigger 3b: assumption disputed while .bend still checks and passes!
    t3b_cand = tmp_path / "t3b"
    _seed_chain(t3b_cand, _ChainOpts(asm_stance="disputed"))
    by_id = _by_claim(_dual_analyze(tmp_path, base, t3b_cand))
    assert by_id["FCL-FV0401"]["status"] == "stale"
    assert any(h["trigger"] == "assumption_changed" for h in by_id["FCL-FV0401"]["triggers"])

    # Trigger 3c: code file linked from assumption changed while .bend still checks!
    by_id = _by_claim(
        _dual_analyze(tmp_path, base, clean_cand, changed_paths=("src/validator.py",))
    )
    assert by_id["FCL-FV0401"]["status"] == "stale"
    assert any(h["trigger"] == "assumption_changed" for h in by_id["FCL-FV0401"]["triggers"])


def test_tree_and_sqlite_views_identical_across_source_upstream_bfs_and_toolchain_triggers(
    tmp_path: Path,
) -> None:
    base = tmp_path / "base"
    _seed_chain(base)

    # Trigger 4: formal source changed / sourceClosureSha256 mismatch.
    t4_cand = tmp_path / "t4"
    _seed_chain(t4_cand, _ChainOpts(up_closure_override=formal_bytes_sha256(b"old-closure")))
    by_id = _by_claim(_dual_analyze(tmp_path, base, t4_cand))
    assert by_id["FCL-FV0401"]["status"] == "stale"
    assert any(h["trigger"] == "formal_source_changed" for h in by_id["FCL-FV0401"]["triggers"])

    # Trigger 5: upstream helper body changed under IDENTICAL TYPE -> emittedBendttSha256 changed
    # -> conservative BFS cascades through FCL-FV0402 to FCL-FV0403!
    t5_cand = tmp_path / "t5"
    _seed_chain(
        t5_cand,
        _ChainOpts(
            up_bytes=b"def helper : Nat -> Nat = lambda x. x\n-- helper body revised\ndef thm_up : Nat -> Nat = helper\n",
            up_emitted=_EMIT_UP_V2,
            up_executed_at="2026-12-22T12:00:00+00:00",
        ),
    )
    by_id = _by_claim(_dual_analyze(tmp_path, base, t5_cand))
    assert by_id["FCL-FV0401"]["status"] == "verified"
    assert by_id["FCL-FV0401"]["needsReplay"] is True
    assert by_id["FCL-FV0402"]["status"] == "stale"
    assert by_id["FCL-FV0403"]["status"] == "stale"
    mid_hits = [
        h for h in by_id["FCL-FV0402"]["triggers"] if h["trigger"] == "upstream_claim_changed"
    ]
    down_hits = [
        h for h in by_id["FCL-FV0403"]["triggers"] if h["trigger"] == "upstream_claim_changed"
    ]
    assert mid_hits and mid_hits[0]["upstreamPath"] == ("FCL-FV0401", "FCL-FV0402")
    assert down_hits and down_hits[0]["upstreamPath"] == (
        "FCL-FV0401",
        "FCL-FV0402",
        "FCL-FV0403",
    )

    # Trigger 6: toolchain resolutionId differs from packaged manifest.
    t6_cand = tmp_path / "t6"
    _seed_chain(t6_cand, _ChainOpts(up_resolution="bend2-old-toolchain"))
    by_id = _by_claim(_dual_analyze(tmp_path, base, t6_cand))
    assert by_id["FCL-FV0401"]["status"] == "stale"
    assert any(h["trigger"] == "toolchain_changed" for h in by_id["FCL-FV0401"]["triggers"])


def test_removed_edges_between_base_and_candidate_are_detected_identically(tmp_path: Path) -> None:
    base = tmp_path / "base"
    _seed_chain(base)

    cand = tmp_path / "removed"
    _seed_chain(
        cand,
        _ChainOpts(
            up_code_scope=(),
            up_assumptions=(),
            mid_depends=(),
            include_anchor=False,
        ),
    )
    report = _dual_analyze(tmp_path, base, cand)
    by_id = _by_claim(report)
    up_triggers = {h["trigger"] for h in by_id["FCL-FV0401"]["triggers"]}
    assert "code_or_anchor_changed" in up_triggers
    assert "assumption_changed" in up_triggers
    assert by_id["FCL-FV0401"]["status"] == "stale"
    mid_triggers = {h["trigger"] for h in by_id["FCL-FV0402"]["triggers"]}
    assert "upstream_claim_changed" in mid_triggers
    assert by_id["FCL-FV0402"]["status"] == "stale"


def test_unreadable_corrupt_or_missing_inputs_return_explicit_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cand = tmp_path / "corrupt"
    _seed_chain(cand)
    # Remove referenced proof package so claim has a missing package target, and add corrupt JSON.
    (cand / record_path("proof_package", "PPK-FV0402", "mid")).unlink()
    corrupt_path = cand / "knowledge/formal-claims/FCL-BAD001-corrupt.json"
    corrupt_path.write_text("{not-json", encoding="utf-8")

    base = tmp_path / "base"
    _seed_chain(base)

    tree_base = TreeFormalGraphView.from_tree(knowledge_tree_from_directory(base))
    tree_cand = TreeFormalGraphView.from_tree(knowledge_tree_from_directory(cand))
    base_db = tmp_path / "base.sqlite"
    cand_db = tmp_path / "cand.sqlite"
    build_index(directory_snapshot(base), base_db)
    build_index(directory_snapshot(cand), cand_db)

    opts = FormalImpactOptions(manifest=_MANIFEST)
    tree_report = analyze_formal_impact(base=tree_base, candidate=tree_cand, options=opts)
    with KnowledgeIndex(base_db) as idx_b, KnowledgeIndex(cand_db) as idx_c:
        sql_report = analyze_formal_impact(
            base=SqliteFormalGraphView.from_directory(idx_b, base),
            candidate=SqliteFormalGraphView.from_directory(idx_c, cand),
            options=opts,
        )

    assert tree_report.state == "incomplete"
    assert sql_report.state == "incomplete"
    assert any("FCL-BAD001" in d.input for d in tree_report.incomplete)
    assert any("FCL-BAD001" in d.input for d in sql_report.incomplete)
    assert any(c.claimId == "FCL-FV0402" and c.status == "incomplete" for c in tree_report.claims)
    assert any(c.claimId == "FCL-FV0402" and c.status == "incomplete" for c in sql_report.claims)

    # Unreadable base snapshot -> explicit incomplete.
    no_base = analyze_formal_impact(
        base=None,
        candidate=tree_base,
        options=FormalImpactOptions(manifest=_MANIFEST, base_problem="git tree unreadable"),
    )
    assert no_base.state == "incomplete"
    assert any(d.input == "K_B" for d in no_base.incomplete)

    # Unreadable manifest -> explicit incomplete.
    monkeypatch.setattr(
        "agents_remember.application.verification_impact.engine.load_toolchain_manifest",
        lambda: (_ for _ in ()).throw(VerificationError("manifest_error", "broken manifest")),
    )
    bad_manifest = analyze_formal_impact(base=tree_base, candidate=tree_base)
    assert bad_manifest.state == "incomplete"
    assert any(d.input == "toolchain_manifest" for d in bad_manifest.incomplete)


def test_formal_exception_binding_and_auto_revert_on_drift_both_views(tmp_path: Path) -> None:
    base = tmp_path / "base"
    _seed_chain(base)

    exc = {
        "authorizer": "developer",
        "task": "261222-FV3-L4",
        "reason": "Developer accepted temporary exception while model is updated.",
        "boundTargetRevision": 1,
        "boundCodeScopeBlobs": {"src/core.py": _BLOB_A_V1},
        "boundAssumptionRevisions": {"ASM-FV0401": 1},
        "recordedAt": "2026-12-22T15:00:00+00:00",
    }
    cand_ok = tmp_path / "exc_ok"
    _seed_chain(cand_ok, _ChainOpts(asm_stance="disputed", up_exception=exc))

    # Valid binding -> status "exception", NEVER "verified".
    ok_report = _dual_analyze(
        tmp_path,
        base,
        cand_ok,
        changed_paths=("src/core.py",),
        code_blobs={"src/core.py": _BLOB_A_V1},
    )
    up_ok = _by_claim(ok_report)["FCL-FV0401"]
    assert up_ok["status"] == "exception"
    assert up_ok["exceptionValid"] is True
    assert up_ok["needsReplay"] is False

    # Drift 1: codeScope blob changed -> auto-reverts to "stale".
    blob_drift = _dual_analyze(
        tmp_path,
        base,
        cand_ok,
        changed_paths=("src/core.py",),
        code_blobs={"src/core.py": _BLOB_A_V2},
    )
    up_blob = _by_claim(blob_drift)["FCL-FV0401"]
    assert up_blob["status"] == "stale"
    assert up_blob["exceptionValid"] is False

    # Drift 2: assumption revision changed -> auto-reverts to "stale".
    cand_asm_drift = tmp_path / "exc_asm_drift"
    _seed_chain(cand_asm_drift, _ChainOpts(asm_rev=2, up_exception=exc))
    asm_drift = _dual_analyze(
        tmp_path, base, cand_asm_drift, code_blobs={"src/core.py": _BLOB_A_V1}
    )
    assert _by_claim(asm_drift)["FCL-FV0401"]["status"] == "stale"

    # Drift 3: target revision changed -> auto-reverts to "stale".
    cand_target_drift = tmp_path / "exc_target_drift"
    _seed_chain(cand_target_drift, _ChainOpts(inv_rev=2, up_exception=exc))
    target_drift = _dual_analyze(
        tmp_path, base, cand_target_drift, code_blobs={"src/core.py": _BLOB_A_V1}
    )
    assert _by_claim(target_drift)["FCL-FV0401"]["status"] == "stale"

    # Unreadable code blob -> explicit incomplete (never silently valid).
    tree_cand = TreeFormalGraphView.from_tree(knowledge_tree_from_directory(cand_ok))

    def _boom(_path: str) -> str | None:
        raise CodeBlobLookupError("git cat-file failed")

    unreadable = analyze_formal_impact(
        base=tree_cand,
        candidate=tree_cand,
        options=FormalImpactOptions(manifest=_MANIFEST, candidate_code_blobs=_boom),
    )
    assert unreadable.state == "incomplete"
    assert _by_claim(unreadable.model_dump())["FCL-FV0401"]["status"] == "incomplete"


def test_sqlite_single_file_impact_query_avoids_whole_repo_deserialization(
    tmp_path: Path,
) -> None:
    repo_mem = tmp_path / "wide"
    _seed_chain(repo_mem)
    # Seed 15 unrelated formal claims, packages, and invariants.
    for i in range(15):
        inv_id = f"INV-UNR{i:03d}"
        pkg_id = f"PPK-UNR{i:03d}"
        fcl_id = f"FCL-UNR{i:03d}"
        src_rel = f"knowledge/formal-sources/unr_{i}/spec.bend"
        sha = _write_bytes(repo_mem, src_rel, f"def thm_{i} : Nat -> Nat = lambda x. x\n".encode())
        decl = formal_declaration_digest(f"unr_{i}/thm_{i}", "Nat -> Nat")
        _write_json(
            repo_mem,
            record_path("invariant", inv_id, f"unr-{i}"),
            {
                "schema": "ar-invariant/v1",
                "id": inv_id,
                "revision": 1,
                "origin": _ORIGIN,
                "statement": f"Unrelated rule {i}.",
                "applicability": "Unrelated.",
                "conditions": [],
                "exclusions": [],
                "supersedes": [],
                "admission": {
                    "criteria": ["prevents_costly_mistake"],
                    "justification": "Unrelated.",
                },
            },
        )
        _write_json(
            repo_mem,
            record_path("proof_package", pkg_id, f"unr-{i}"),
            _package_doc(
                _PkgSpec(
                    pkg_id=pkg_id,
                    src_rel=src_rel,
                    src_sha=sha,
                    emitted_sha=formal_bytes_sha256(f"emit-{i}".encode()),
                    decls=((f"thm_{i}", f"unr_{i}/thm_{i}", decl),),
                )
            ),
        )
        _write_json(
            repo_mem,
            record_path("formal_claim", fcl_id, f"unr-{i}"),
            {
                "schema": "ar-formal-claim/v1",
                "id": fcl_id,
                "revision": 1,
                "origin": _ORIGIN,
                "title": f"Unrelated claim {i}",
                "packageId": pkg_id,
                "declarationName": f"thm_{i}",
                "declarationDigest": decl,
                "covers": {
                    "targetId": inv_id,
                    "targetRevision": 1,
                    "clauseSummary": f"Covers {inv_id}.",
                },
                "assumptions": [],
                "codeScope": [f"src/unrelated_{i}.py"],
                "dependsOnClaims": [],
            },
        )

    db_path = tmp_path / "wide.sqlite"
    build_index(directory_snapshot(repo_mem), db_path)

    tree_view = TreeFormalGraphView.from_tree(knowledge_tree_from_directory(repo_mem))
    tree_narrow = analyze_formal_paths_impact(tree_view, ["src/core.py"], manifest=_MANIFEST)

    executed_sql: list[str] = []
    with KnowledgeIndex(db_path) as index:
        original_query_rows = index.query_rows

        def _spy_query_rows(
            sql: str, parameters: tuple[Any, ...] = ()
        ) -> tuple[tuple[Any, ...], ...]:
            executed_sql.append(sql)
            return original_query_rows(sql, parameters)

        index.query_rows = _spy_query_rows  # type: ignore[method-assign]
        sql_view = SqliteFormalGraphView.from_directory(index, repo_mem)
        sql_narrow = analyze_formal_paths_impact(sql_view, ["src/core.py"], manifest=_MANIFEST)

    assert tree_narrow.model_dump() == sql_narrow.model_dump()
    assert {c.claimId for c in sql_narrow.claims} == {"FCL-FV0401", "FCL-FV0402", "FCL-FV0403"}
    # Zero full-table scan of ix_formal_claim or ix_record!
    assert not any("ORDER BY id" in sql and "WHERE" not in sql for sql in executed_sql)
    assert not any("FCL-UNR" in str(claim.claimId) for claim in sql_narrow.claims)
