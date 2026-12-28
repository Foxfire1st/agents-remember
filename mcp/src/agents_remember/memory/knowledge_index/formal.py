"""Populate the derived formal-verification index tables during index build.

Writes ``ix_formal_package``, ``ix_formal_claim``, and ``ix_formal_edge`` deterministically from
the already-parsed ``ProofPackageRecord`` and ``FormalClaimRecord`` models of one memory tree.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import apsw

from agents_remember.models.knowledge_files.ids import RECORD_PREFIXES
from agents_remember.models.knowledge_files.records import (
    FormalClaimRecord,
    ProofPackageRecord,
)

if TYPE_CHECKING:
    from agents_remember.memory.knowledge_index.build import ParsedTree


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _formal_edges(claim: FormalClaimRecord) -> list[tuple[str, str, str, str]]:
    target_kind = (
        "invariant"
        if claim.covers.targetId.startswith(f"{RECORD_PREFIXES['invariant']}-")
        else "family"
    )
    edges: list[tuple[str, str, str, str]] = [
        (claim.id, "covers", target_kind, claim.covers.targetId),
        (claim.id, "package", "proof_package", claim.packageId),
    ]
    edges.extend((claim.id, "assumption", "assumption", asm_id) for asm_id in claim.assumptions)
    edges.extend((claim.id, "code_scope", "code_file", path) for path in claim.codeScope)
    edges.extend(
        (claim.id, "depends_on_claim", "formal_claim", dep_id) for dep_id in claim.dependsOnClaims
    )
    return edges


def _package_row(path: str, record: ProofPackageRecord) -> tuple[Any, ...]:
    run = record.latestRun
    return (
        record.id,
        path,
        record.revision,
        record.status or "",
        record.title,
        record.engine,
        record.toolchainResolutionId,
        record.entrypoint,
        None if run is None else run.outcome,
        None if run is None else run.resolutionId,
        None if run is None else run.sourceClosureSha256,
        None if run is None else run.emittedBendttSha256,
        None if run is None else run.kernelBinarySha256,
        None if run is None else int(run.negativeControlPassed),
        None if run is None else run.executedAt,
        _json(record.to_document()),
    )


def _claim_row(path: str, record: FormalClaimRecord) -> tuple[Any, ...]:
    return (
        record.id,
        path,
        record.revision,
        record.status or "",
        record.title,
        record.packageId,
        record.declarationName,
        record.declarationDigest,
        record.covers.targetId,
        record.covers.targetRevision,
        int(record.exception is not None),
        _json(record.to_document()),
    )


def write_formal_rows(connection: apsw.Connection, parsed: ParsedTree) -> None:
    """Populate ``ix_formal_package``, ``ix_formal_claim``, and ``ix_formal_edge``."""

    package_rows: list[tuple[Any, ...]] = []
    claim_rows: list[tuple[Any, ...]] = []
    edge_rows: list[tuple[str, str, str, str]] = []

    for record_id in sorted(parsed.records):
        indexed = parsed.records[record_id]
        record = indexed.record
        if isinstance(record, ProofPackageRecord):
            package_rows.append(_package_row(indexed.path, record))
        elif isinstance(record, FormalClaimRecord):
            claim_rows.append(_claim_row(indexed.path, record))
            edge_rows.extend(_formal_edges(record))

    if package_rows:
        connection.executemany(
            "INSERT INTO ix_formal_package (id, path, revision, status, title, engine, "
            "toolchain_resolution_id, entrypoint, latest_outcome, latest_resolution_id, "
            "latest_source_closure_sha256, latest_emitted_bendtt_sha256, "
            "latest_kernel_binary_sha256, latest_negative_control_passed, latest_executed_at, "
            "document) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            package_rows,
        )
    if claim_rows:
        connection.executemany(
            "INSERT INTO ix_formal_claim (id, path, revision, status, title, package_id, "
            "declaration_name, declaration_digest, target_id, target_revision, has_exception, "
            "document) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            claim_rows,
        )
    if edge_rows:
        connection.executemany(
            "INSERT INTO ix_formal_edge (claim_id, relation, target_kind, target_id) "
            "VALUES (?, ?, ?, ?)",
            edge_rows,
        )
