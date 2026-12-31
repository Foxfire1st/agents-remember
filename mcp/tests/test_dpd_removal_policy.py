"""Exhaustive finite-table parity and unit regression proofs for DPD-* removal policy.

Covers the pure finite admission helpers in ``history_writer_checks.py`` and their three
enforcement boundaries: validator ``R09-history-rows`` / ``R27.4-record-kept``, writer
``owner_history_problems``, and writer ``_record_row_subject`` re-authoring.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any

from agents_remember.application.knowledge_writer.handoff import RowRequest
from agents_remember.application.knowledge_writer.history_check import (
    owner_history_problems,
    prewrite_retired_dependent_row,
    retired_dpd_revision,
)
from agents_remember.application.knowledge_writer.memory_state import MemoryState, Owner
from agents_remember.application.knowledge_writer.writer import WriteRequest, write_knowledge
from agents_remember.memory_quality.knowledge_validator.context_builder import (
    build_validation_context,
)
from agents_remember.memory_quality.knowledge_validator.parsed import parse_tree
from agents_remember.memory_quality.knowledge_validator.registry import ValidationContext
from agents_remember.memory_quality.knowledge_validator.rules_admission import (
    _retired_row_answers,
    check_record_kept,
)
from agents_remember.memory_quality.knowledge_validator.rules_history import check_history_rows
from agents_remember.memory_quality.knowledge_validator.rules_structure import check_history_frozen
from agents_remember.memory_quality.knowledge_validator.trees import KnowledgeTree
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files.history import (
    HistoryFile,
    RecordRow,
)
from agents_remember.models.knowledge_files.history_writer_checks import (
    DEPENDENT_ID_PREFIX,
    ValidatorAbsentSubjectObs,
    WriterRetiredSubjectObs,
    is_dependent_id,
    is_dependent_retirement_row,
    retired_dependent_ids,
    validator_absent_subject_admitted,
    validator_retiring_row_grounds_removal,
    writer_owner_history_admitted,
    writer_reauthor_absent_subject_admitted,
    writer_removal_grounded,
)
from knowledge_validator_test_support import encode, tree
from knowledge_writer_test_support import build_world, commit_all, git

DPD_ID = "DPD-VXKNMA"
DPD_FAKE = "DPD-FAKE99"
DEC_ID = "DEC-AAAAAA"
WKN_ID = "WKN-BBBBBB"
INV_ID = "INV-CCCCCC"
FAM_ID = "FAM-DDDDDD"

LAYOUT_JSON = encode({"schema": "ar-memory-layout/v2", "conversion": "1"})


def _history_bytes(
    leaf: str,
    rows: list[dict[str, Any]],
    *,
    closed: bool = False,
    attempt: int | None = None,
) -> bytes:
    doc: dict[str, Any] = {
        "schema": "ar-history/v1",
        "leaf": leaf,
        "closed": closed,
        "rows": rows,
    }
    if attempt is not None:
        doc["attempt"] = attempt
    return encode(doc)


def _record_row(
    row_id: str,
    subject: str,
    disposition: str,
    *,
    revision: int = 3,
    **extra: Any,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": row_id,
        "subject": subject,
        "disposition": disposition,
        "reason": extra.get("reason", "Document disposition recorded."),
        "items": extra.get("items") or [],
        "revision": revision,
    }
    if extra.get("effect") is not None:
        row["effect"] = extra["effect"]
    if extra.get("deferral_ids") is not None:
        row["deferralIds"] = extra["deferral_ids"]
    return row


def _dpd_file(
    record_id: str = DPD_ID,
    *,
    revision: int = 3,
    document: str = "docs/removed.md",
    schema: str = "ar-dependent/v1",
    body_id: str | None = None,
) -> bytes:
    return encode(
        {
            "schema": schema,
            "id": body_id or record_id,
            "revision": revision,
            "document": document,
            "stands_on": [{"kind": "file", "path": "pkg/landing.py", "blob": "a" * 40}],
            "confirmed": {
                "task": "261112-BUG-L38",
                "role": "curator",
                "commit": "b" * 40,
                "statement": "Document matches code.",
            },
            "origin": {"task": "261112-BUG", "leaf": "261112-BUG-L38"},
        }
    )


def _subject_findings(context: ValidationContext) -> list[str]:
    return [
        f"{f.path}:{f.field}:{f.message}"
        for f in check_history_rows(context)
        if f.field.endswith(".subject")
    ]


# --------------------------------------------------------------------------------------------------
# 1. Exhaustive finite-table parity tests (1-to-1 with Bend2 formal proof model)
# --------------------------------------------------------------------------------------------------


def test_validator_absent_subject_policy_exhaustive_table_parity() -> None:
    """Exhaustive 2^7 Cartesian sweep verifying all validator policy clauses."""

    bools = (False, True)
    checked = 0
    for (
        is_dep,
        is_rec,
        is_ret,
        is_active,
        has_bases,
        in_base,
        has_grounded,
    ) in itertools.product(bools, repeat=7):
        checked += 1
        obs = ValidatorAbsentSubjectObs(
            is_dependent=is_dep,
            is_record_row=is_rec,
            is_retired_retire=is_ret,
            is_active_file=is_active,
            has_bases=has_bases,
            in_base_records=in_base,
            has_grounded_retirer=has_grounded,
        )
        grounds = validator_retiring_row_grounds_removal(obs)
        admitted = validator_absent_subject_admitted(obs)

        expected_grounds = (
            is_dep and is_rec and is_ret and ((not has_bases) or (not is_active) or in_base)
        )
        expected_admitted = (
            is_dep
            and is_rec
            and (expected_grounds if is_ret else ((not is_active) and has_grounded))
        )
        assert grounds is expected_grounds, obs
        assert admitted is expected_admitted, obs

        # Formal claim 1: non-widening across record kinds.
        if not is_dep or not is_rec:
            assert not grounds
            assert not admitted
        # Formal claim 2: base-backed active anti-fabrication.
        if has_bases and is_active and not in_base:
            assert not grounds
            assert not admitted
        # Formal claim 3: open/active history never admits non-retired rows; closed historical rows pass.
        if is_active and not is_ret:
            assert not admitted
        if not is_active and is_dep and is_rec and not is_ret and has_grounded:
            assert admitted
    assert checked == 128


def test_writer_policy_exhaustive_table_parity_and_idempotence() -> None:
    """Exhaustive 2^9 Cartesian sweep verifying writer owner-check and re-authoring parity."""

    bools = (False, True)
    checked = 0
    for (
        is_dep,
        is_rec,
        is_ret,
        removed_now,
        has_base,
        in_base_dep,
        in_base_hist,
        prewrite_open,
        valid_rev,
    ) in itertools.product(bools, repeat=9):
        checked += 1
        obs = WriterRetiredSubjectObs(
            is_dependent=is_dep,
            is_record_row=is_rec,
            is_retired_retire=is_ret,
            removed_now=removed_now,
            has_base=has_base,
            in_base_dependent=in_base_dep,
            in_base_own_retired_history=in_base_hist,
            prewrite_open_retired_row=prewrite_open,
            has_valid_revision=valid_rev,
        )
        grounded = writer_removal_grounded(obs)
        owner_ok = writer_owner_history_admitted(obs)
        reauthor_ok = writer_reauthor_absent_subject_admitted(obs)

        expected_grounded = removed_now or (has_base and (in_base_dep or in_base_hist))
        expected_owner = is_dep and is_rec and is_ret and expected_grounded
        expected_reauthor = expected_owner and prewrite_open and valid_rev

        assert grounded is expected_grounded, obs
        assert owner_ok is expected_owner, obs
        assert reauthor_ok is expected_reauthor, obs

        # Formal claim 1: non-widening across record kinds and dispositions.
        if not is_dep or not is_rec or not is_ret:
            assert not owner_ok
            assert not reauthor_ok
        # Formal claim 2: fail closed when base is absent and not removed in this call.
        if not has_base and not removed_now:
            assert not grounded
            assert not owner_ok
            assert not reauthor_ok
        # Formal claim 4: re-authoring strictly implies owner-history admission and requires prewrite+rev.
        if reauthor_ok:
            assert owner_ok
            assert prewrite_open and valid_rev
    assert checked == 512

    # Multi-write idempotence and 3-boundary agreement for a base DPD-* retired by an active leaf.
    for removed_now in (True, False):
        w_obs = WriterRetiredSubjectObs(
            is_dependent=True,
            is_record_row=True,
            is_retired_retire=True,
            removed_now=removed_now,
            has_base=True,
            in_base_dependent=True,
            in_base_own_retired_history=False,
            prewrite_open_retired_row=True,
            has_valid_revision=True,
        )
        v_obs = ValidatorAbsentSubjectObs(
            is_dependent=True,
            is_record_row=True,
            is_retired_retire=True,
            is_active_file=True,
            has_bases=True,
            in_base_records=True,
            has_grounded_retirer=True,
        )
        assert writer_owner_history_admitted(w_obs)
        assert writer_reauthor_absent_subject_admitted(w_obs)
        assert validator_absent_subject_admitted(v_obs)


# --------------------------------------------------------------------------------------------------
# 2. Exact DPD- prefix and retired-dependent lookup isolation (context_builder & rules_admission)
# --------------------------------------------------------------------------------------------------


def test_exact_dependent_prefix_and_retired_lookup_do_not_leak_non_dependents() -> None:
    assert DEPENDENT_ID_PREFIX == "DPD-"
    assert is_dependent_id(DPD_ID)
    assert not is_dependent_id("DPD")
    assert not is_dependent_id("DPDX-AAAAAA")
    assert not is_dependent_id(DEC_ID)
    assert not is_dependent_id(f"membership:{DPD_ID}")

    dpd_retired = RecordRow.model_validate(
        _record_row("ROW-AAA111", DPD_ID, "retired", effect="retire", revision=4)
    )
    dpd_changed = RecordRow.model_validate(
        _record_row("ROW-AAA112", DPD_ID, "changed", effect="clarify", revision=4)
    )
    dec_retired = RecordRow.model_validate(
        _record_row("ROW-AAA113", DEC_ID, "retired", effect="retire", revision=2)
    )
    wkn_retired = RecordRow.model_validate(
        _record_row("ROW-AAA114", WKN_ID, "retired", effect="retire", revision=1)
    )
    assert is_dependent_retirement_row(dpd_retired)
    assert not is_dependent_retirement_row(dpd_changed)
    assert not is_dependent_retirement_row(dec_retired)
    assert not is_dependent_retirement_row(wkn_retired)

    history = HistoryFile.model_validate(
        {
            "schema": "ar-history/v1",
            "leaf": "261112-BUG-L1",
            "closed": False,
            "rows": [
                _record_row("ROW-AAA111", DPD_ID, "retired", effect="retire", revision=4),
                _record_row("ROW-AAA113", DEC_ID, "retired", effect="retire", revision=2),
                _record_row("ROW-AAA114", WKN_ID, "retired", effect="retire", revision=1),
            ],
        }
    )
    assert retired_dependent_ids([history]) == frozenset({DPD_ID})

    cand = tree(
        {
            "knowledge/layout.json": LAYOUT_JSON,
            "knowledge/history/261112-BUG-L1.json": _history_bytes(
                "261112-BUG-L1",
                [
                    _record_row("ROW-AAA111", DPD_ID, "retired", effect="retire", revision=4),
                    _record_row("ROW-AAA113", DEC_ID, "retired", effect="retire", revision=2),
                    _record_row("ROW-AAA114", WKN_ID, "retired", effect="retire", revision=1),
                ],
                closed=False,
            ),
        }
    )
    ctx_with_artifacts = build_validation_context(cand)
    assert ctx_with_artifacts.artifacts is not None
    assert ctx_with_artifacts.artifacts.retired_record_ids == frozenset({DPD_ID})
    assert _retired_row_answers(ctx_with_artifacts, DPD_ID)
    assert not _retired_row_answers(ctx_with_artifacts, DEC_ID)
    assert not _retired_row_answers(ctx_with_artifacts, WKN_ID)

    # Bare ValidationContext (artifacts=None) must agree identically.
    ctx_bare = ValidationContext(candidate=cand, parsed=parse_tree(cand))
    assert _retired_row_answers(ctx_bare, DPD_ID)
    assert not _retired_row_answers(ctx_bare, DEC_ID)


# --------------------------------------------------------------------------------------------------
# 3. Defect 1: R09-history-rows across leaf pub, master multi-leaf, sync merge, no-base KIC, & negatives
# --------------------------------------------------------------------------------------------------


def test_validator_r09_routes_and_negative_controls() -> None:
    # 3a) Leaf publication removing DPD_ID with closed historical leaves -> PASS.
    base_files = {
        "knowledge/layout.json": LAYOUT_JSON,
        f"knowledge/dependents/{DPD_ID}-removed.json": _dpd_file(DPD_ID, revision=5),
        "knowledge/history/261112-BUG-L38.json": _history_bytes(
            "261112-BUG-L38",
            [_record_row("ROW-AAA001", DPD_ID, "changed", effect="clarify", revision=4)],
            closed=True,
        ),
        "knowledge/history/261112-BUG-L92.json": _history_bytes(
            "261112-BUG-L92",
            [
                _record_row(
                    "ROW-AAA002",
                    DPD_ID,
                    "deferred",
                    revision=5,
                    deferral_ids=["DFR-AAA111"],
                )
            ],
            closed=True,
        ),
    }
    base_tree = tree(base_files)

    cand_files = {
        "knowledge/layout.json": LAYOUT_JSON,
        "knowledge/history/261112-BUG-L38.json": base_files[
            "knowledge/history/261112-BUG-L38.json"
        ],
        "knowledge/history/261112-BUG-L92.json": base_files[
            "knowledge/history/261112-BUG-L92.json"
        ],
        "knowledge/history/261231-BMK-L1.json": _history_bytes(
            "261231-BMK-L1",
            [_record_row("ROW-B9X6NV", DPD_ID, "retired", effect="retire", revision=5)],
            closed=True,
        ),
    }
    cand_tree = tree(cand_files)
    ctx_leaf_pub = build_validation_context(cand_tree, bases=(base_tree,), leaf_publication=True)
    assert ctx_leaf_pub.parsed.problems == (), ctx_leaf_pub.parsed.problems
    assert len(ctx_leaf_pub.parsed.histories) == 3
    assert _subject_findings(ctx_leaf_pub) == []
    assert list(check_record_kept(ctx_leaf_pub)) == []

    # 3b) Base-free KIC after closure -> PASS.
    ctx_nobase_kic = build_validation_context(cand_tree, bases=(), leaf_publication=False)
    assert _subject_findings(ctx_nobase_kic) == []

    # 3c) Master multi-leaf landing: L1 (closed, not in main) confirmed DPD_ID, L2 (closed) retired it -> PASS.
    master_files = {
        **cand_files,
        "knowledge/history/261231-BMK-L0.json": _history_bytes(
            "261231-BMK-L0",
            [_record_row("ROW-NEW001", DPD_ID, "changed", effect="clarify", revision=5)],
            closed=True,
        ),
    }
    ctx_master = build_validation_context(
        tree(master_files), bases=(base_tree,), leaf_publication=False
    )
    assert _subject_findings(ctx_master) == []

    # 3d) Subsequent leaf after DPD_ID is already absent from new base -> PASS.
    next_leaf_files = {
        **cand_files,
        "knowledge/history/261231-BMK-L2.json": _history_bytes("261231-BMK-L2", [], closed=False),
    }
    ctx_subsequent = build_validation_context(
        tree(next_leaf_files), bases=(cand_tree,), leaf_publication=True
    )
    assert _subject_findings(ctx_subsequent) == []

    # Negative 1: Fabricated DPD-* retired row in open or hand-closed leaf with bases -> REFUSED.
    for closed_flag in (False, True):
        fab_tree = tree(
            {
                **cand_files,
                "knowledge/history/261231-BMK-L2.json": _history_bytes(
                    "261231-BMK-L2",
                    [_record_row("ROW-FAB001", DPD_FAKE, "retired", effect="retire", revision=1)],
                    closed=closed_flag,
                ),
            }
        )
        ctx_fab = build_validation_context(fab_tree, bases=(cand_tree,), leaf_publication=True)
        assert ctx_fab.parsed.problems == (), ctx_fab.parsed.problems
        findings = _subject_findings(ctx_fab)
        assert any(DPD_FAKE in msg for msg in findings), (closed_flag, findings)

    # Negative 2: New non-retired row on already-retired DPD-* in open or hand-closed leaf -> REFUSED.
    for disp, eff, dfr in (
        ("changed", "clarify", None),
        ("no_impact", None, None),
        ("deferred", None, ["DFR-AAA222"]),
        ("re_deferred", None, ["DFR-AAA222"]),
        ("deferral_lifted", None, ["DFR-AAA222"]),
    ):
        for closed_flag in (False, True):
            bad_tree = tree(
                {
                    **cand_files,
                    "knowledge/history/261231-BMK-L2.json": _history_bytes(
                        "261231-BMK-L2",
                        [
                            _record_row(
                                "ROW-BAD001",
                                DPD_ID,
                                disp,
                                effect=eff,
                                revision=5,
                                deferral_ids=dfr,
                            )
                        ],
                        closed=closed_flag,
                    ),
                }
            )
            ctx_bad = build_validation_context(bad_tree, bases=(cand_tree,), leaf_publication=True)
            assert ctx_bad.parsed.problems == (), ctx_bad.parsed.problems
            findings = _subject_findings(ctx_bad)
            assert any(DPD_ID in msg for msg in findings), (disp, closed_flag, findings)

    # Negative 3: Missing retirement (DPD_ID deleted without any retired row) -> REFUSED.
    no_ret_tree = tree(
        {
            "knowledge/layout.json": LAYOUT_JSON,
            "knowledge/history/261112-BUG-L38.json": base_files[
                "knowledge/history/261112-BUG-L38.json"
            ],
        }
    )
    ctx_no_ret = build_validation_context(no_ret_tree, bases=(base_tree,), leaf_publication=True)
    assert ctx_no_ret.parsed.problems == (), ctx_no_ret.parsed.problems
    assert any(DPD_ID in msg for msg in _subject_findings(ctx_no_ret))
    assert any(DPD_ID in f.message for f in check_record_kept(ctx_no_ret))

    # Negative 4: Modified frozen historical leaf bytes -> REFUSED by R22.7.
    tampered_tree = tree(
        {
            **cand_files,
            "knowledge/history/261112-BUG-L38.json": _history_bytes(
                "261112-BUG-L38",
                [
                    _record_row(
                        "ROW-AAA001",
                        DPD_ID,
                        "changed",
                        effect="clarify",
                        revision=4,
                        reason="Tampered historical bytes.",
                    )
                ],
                closed=True,
            ),
        }
    )
    ctx_tampered = build_validation_context(
        tampered_tree, bases=(base_tree,), leaf_publication=True
    )
    assert ctx_tampered.parsed.problems == (), ctx_tampered.parsed.problems
    assert any("261112-BUG-L38.json" in f.path for f in check_history_frozen(ctx_tampered))

    # Negative 5: Non-DPD ghosts (INV, FAM, DEC, WKN, membership:INV) -> REFUSED even in closed leaves.
    ghost_rows = [
        _record_row("ROW-GH0001", DEC_ID, "retired", effect="retire", revision=1),
        _record_row("ROW-GH0002", WKN_ID, "retired", effect="retire", revision=1),
        {
            "id": "ROW-GH0003",
            "subject": f"membership:{INV_ID}",
            "disposition": "no_family",
            "reason": "Ghost membership.",
            "items": [],
            "revision": 1,
            "considered": [],
        },
        {
            "id": "ROW-GH0004",
            "subject": FAM_ID,
            "disposition": "retired",
            "reason": "Ghost family.",
            "items": [],
            "examined": [],
            "revision": 1,
        },
    ]
    ghost_tree = tree(
        {
            "knowledge/layout.json": LAYOUT_JSON,
            "knowledge/history/261112-BUG-L1.json": _history_bytes(
                "261112-BUG-L1", ghost_rows, closed=True
            ),
        }
    )
    ctx_ghost = build_validation_context(ghost_tree, bases=(), leaf_publication=False)
    assert ctx_ghost.parsed.problems == (), ctx_ghost.parsed.problems
    ghost_findings = _subject_findings(ctx_ghost)
    for ghost in (DEC_ID, WKN_ID, f"membership:{INV_ID}", FAM_ID):
        assert any(ghost in msg for msg in ghost_findings), (ghost, ghost_findings)


# --------------------------------------------------------------------------------------------------
# 4. Defect 2 & Defect 3: Writer owner_history_problems and _record_row_subject unit checks
# --------------------------------------------------------------------------------------------------


def _memory_state(
    tmp_path: Path,
    *,
    files: dict[str, bytes],
    base_files: dict[str, bytes] | None,
    removed_ids: set[str] | None = None,
) -> MemoryState:
    base_tree = None if base_files is None else KnowledgeTree(label="base", files=base_files)
    state = MemoryState(
        root=tmp_path,
        files=dict(files),
        base=base_tree,
        removed_ids=set(removed_ids or ()),
    )
    return state


def test_owner_history_problems_grounding_and_negative_controls(tmp_path: Path) -> None:
    owner = Owner("261231-BMK", "leaf", "261231-BMK-L1")
    hpath = "knowledge/history/261231-BMK-L1.json"
    retired_hist = _history_bytes(
        owner.id,
        [_record_row("ROW-B9X6NV", DPD_ID, "retired", effect="retire", revision=6)],
        closed=False,
    )
    changed_hist = _history_bytes(
        owner.id,
        [_record_row("ROW-B9X6NV", DPD_ID, "changed", effect="clarify", revision=6)],
        closed=False,
    )

    # 4a) Base is None -> fails closed unless subject in state.removed_ids.
    st_no_base_fail = _memory_state(tmp_path, files={hpath: retired_hist}, base_files=None)
    assert owner_history_problems(st_no_base_fail, owner), "must fail closed when base is None"

    st_no_base_ok = _memory_state(
        tmp_path, files={hpath: retired_hist}, base_files=None, removed_ids={DPD_ID}
    )
    assert owner_history_problems(st_no_base_ok, owner) == []

    # Blanket removed_ids bypass is gone: non-retired row on removed_ids MUST refuse.
    st_non_retired_removed = _memory_state(
        tmp_path, files={hpath: changed_hist}, base_files=None, removed_ids={DPD_ID}
    )
    assert owner_history_problems(st_non_retired_removed, owner)

    # 4b) Base holds valid ar-dependent/v1 with matching id under knowledge/dependents/ -> PASS.
    valid_base = {f"knowledge/dependents/{DPD_ID}-doc.json": _dpd_file(DPD_ID, revision=6)}
    st_base_dep = _memory_state(tmp_path, files={hpath: retired_hist}, base_files=valid_base)
    assert owner_history_problems(st_base_dep, owner) == []

    # Invalid schema or mismatched id under knowledge/dependents/ -> REFUSED.
    bad_schema_base = {
        f"knowledge/dependents/{DPD_ID}-doc.json": _dpd_file(DPD_ID, schema="ar-decision/v1")
    }
    assert owner_history_problems(
        _memory_state(tmp_path, files={hpath: retired_hist}, base_files=bad_schema_base), owner
    )
    bad_id_base = {f"knowledge/dependents/{DPD_ID}-doc.json": _dpd_file(DPD_ID, body_id=DPD_FAKE)}
    assert owner_history_problems(
        _memory_state(tmp_path, files={hpath: retired_hist}, base_files=bad_id_base), owner
    )

    # 4c) Same-owner base history (attempt 1 committed) or earlier frozen own attempt -> PASS.
    st_same_owner_base = _memory_state(
        tmp_path, files={hpath: retired_hist}, base_files={hpath: retired_hist}
    )
    assert owner_history_problems(st_same_owner_base, owner) == []

    closed_att1 = _history_bytes(
        owner.id,
        [_record_row("ROW-B9X6NV", DPD_ID, "retired", effect="retire", revision=6)],
        closed=True,
    )
    att2_path = "knowledge/history/261231-BMK-L1-attempt-2.json"
    att2_hist = _history_bytes(
        owner.id,
        [_record_row("ROW-ATT200", DPD_ID, "retired", effect="retire", revision=6)],
        closed=False,
        attempt=2,
    )
    st_earlier_attempt = _memory_state(
        tmp_path,
        files={hpath: closed_att1, att2_path: att2_hist},
        base_files={hpath: closed_att1},
    )
    assert owner_history_problems(st_earlier_attempt, owner) == []

    # 4d) False owner: another leaf's retired row in base does NOT ground this owner -> REFUSED.
    other_leaf_hist = _history_bytes(
        "261231-BMK-L99",
        [_record_row("ROW-AAA999", DPD_ID, "retired", effect="retire", revision=6)],
        closed=True,
    )
    st_false_owner = _memory_state(
        tmp_path,
        files={hpath: retired_hist},
        base_files={"knowledge/history/261231-BMK-L99.json": other_leaf_hist},
    )
    assert owner_history_problems(st_false_owner, owner)


def test_writer_reauthor_and_multiwrite_lifecycle_unit(tmp_path: Path) -> None:
    """Exercise write #1 removal (with handoff alias), write #2 unrelated, write #3 re-author, and negatives."""

    world = build_world(tmp_path)
    doc_rel = "docs/guide.md"
    (world.code / doc_rel).parent.mkdir(parents=True, exist_ok=True)
    (world.code / doc_rel).write_text("# Guide\n", encoding="utf-8")
    commit_all(world.code, "add guide doc")

    owner = Owner("261231-BMK", "leaf", "261231-BMK-L1")

    def run_write(
        *,
        records: list[dict[str, Any]] | None = None,
        rows: list[dict[str, Any]] | None = None,
        commit: bool = True,
        write_owner: Owner = owner,
    ):
        return write_knowledge(
            WriteRequest(
                memory_root=world.memory,
                code_root=world.code,
                owner=write_owner,
                handoff_path="handoff.json",
                document={"records": records or [], "entries": [], "history": rows or []},
                commit=commit,
                worklist={"schema": "ar-worklist/v1", "items": []},
            )
        )

    # Seed dependent record on base (leaf L01), commit, then add a closed historical leaf L38 confirming it.
    seed = run_write(
        records=[
            {
                "key": "d1",
                "kind": "dependent",
                "slug": "guide-md",
                "fields": {
                    "document": doc_rel,
                    "stands_on": [{"kind": "file", "path": "pkg/landing.py"}],
                    "confirmed": {
                        "task": "261112-BUG-L01",
                        "role": "curator",
                        "statement": "Guide describes landing.",
                    },
                },
            }
        ],
        write_owner=Owner("261112-BUG", "leaf", "261112-BUG-L01"),
    )
    assert seed.state == "written", seed.problems
    dpd_path = next((world.memory / "knowledge/dependents").glob("DPD-*.json"))
    dpd_doc = json.loads(dpd_path.read_text(encoding="utf-8"))
    dpd_id = dpd_doc["id"]
    commit_all(world.memory, "seed dependent record on base")

    # Record historical leaf confirmation and close it on memory base.
    hist_confirm = run_write(
        rows=[
            {
                "subject": dpd_id,
                "disposition": "changed",
                "effect": "clarify",
                "reason": "Historical leaf confirmed guide.",
            }
        ],
        write_owner=Owner("261112-BUG", "leaf", "261112-BUG-L38"),
    )
    assert hist_confirm.state == "written", hist_confirm.problems
    old_hist_path = world.memory / "knowledge/history/261112-BUG-L38.json"
    old_hist = json.loads(old_hist_path.read_text(encoding="utf-8"))
    old_hist["closed"] = True
    old_hist_path.write_text(canonical_text(old_hist), encoding="utf-8")
    commit_all(world.memory, "base with dependent and closed historical leaf")

    # Delete tracked document in code.
    (world.code / doc_rel).unlink()
    commit_all(world.code, "delete guide doc")

    # Negative: same-call removal with non-retired disposition MUST refuse.
    bad_same_call = run_write(
        records=[{"key": "rem1", "kind": "dependent", "id": dpd_id, "remove": True, "fields": {}}],
        rows=[
            {
                "subject": dpd_id,
                "disposition": "changed",
                "effect": "clarify",
                "reason": "Illegal non-retired row on removed dependent.",
            }
        ],
        commit=False,
    )
    assert bad_same_call.state == "refused"

    # Call #1: remove DPD via handoff alias and retire it.
    res1 = run_write(
        records=[{"key": "rem1", "kind": "dependent", "id": dpd_id, "remove": True, "fields": {}}],
        rows=[
            {
                "subject": "handoff:rem1",
                "disposition": "retired",
                "effect": "retire",
                "reason": "Guide document was deleted.",
            }
        ],
        commit=True,
    )
    assert res1.state == "written", (res1.problems, res1.violations)
    assert not dpd_path.exists()
    layout = json.loads((world.memory / "knowledge/layout.json").read_text(encoding="utf-8"))
    assert "dependent_links" not in layout
    leaf_hist_path = world.memory / "knowledge/history/261231-BMK-L1.json"
    hist1 = json.loads(leaf_hist_path.read_text(encoding="utf-8"))
    row1 = next(r for r in hist1["rows"] if r["subject"] == dpd_id)
    orig_row_id = row1["id"]
    orig_rev = row1["revision"]
    assert isinstance(orig_rev, int) and orig_rev >= 1

    # Call #2: unrelated follow-up knowledge_write succeeds without touching DPD.
    res2 = run_write(
        rows=[
            {
                "subject": f"file:{doc_rel}@absent",
                "disposition": "no_invariant",
                "reason": "Deleted document carries no code invariant.",
            }
        ],
        commit=True,
    )
    assert res2.state == "written", (res2.problems, res2.violations)

    # Call #3: revise retired DPD row's reason and items, preserving exact ROW-* ID and revision.
    valid_item = f"sha256:{'a' * 64}"
    res3 = run_write(
        rows=[
            {
                "subject": dpd_id,
                "disposition": "retired",
                "effect": "retire",
                "reason": "Revised reason: guide document removed cleanly.",
                "items": [valid_item],
            }
        ],
        commit=True,
    )
    assert res3.state == "written", (res3.problems, res3.violations)
    hist3 = json.loads(leaf_hist_path.read_text(encoding="utf-8"))
    row3 = next(r for r in hist3["rows"] if r["subject"] == dpd_id)
    assert row3["id"] == orig_row_id
    assert row3["revision"] == orig_rev
    assert row3["reason"] == "Revised reason: guide document removed cleanly."
    assert row3["items"] == [valid_item]

    _assert_writer_reauthor_negatives(world.memory, run_write, owner, dpd_id, orig_rev)
    assert git(world.memory, "status", "--porcelain")


def _assert_writer_reauthor_negatives(
    memory_root: Path,
    run_write: Any,
    owner: Owner,
    dpd_id: str,
    orig_rev: int,
) -> None:
    """Verify non-retired re-authoring, false owner, fabricated DPD, and mutable-row injection refuse."""

    for bad_disp, bad_eff in (("changed", "clarify"), ("no_impact", None)):
        row_req: dict[str, Any] = {
            "subject": dpd_id,
            "disposition": bad_disp,
            "reason": "Illegal non-retired re-authoring.",
        }
        if bad_eff is not None:
            row_req["effect"] = bad_eff
        refused = run_write(rows=[row_req], commit=False)
        assert refused.state == "refused", (bad_disp, refused)

    false_owner = Owner("261231-BMK", "leaf", "261231-BMK-L999")
    refused_false_owner = run_write(
        rows=[
            {
                "subject": dpd_id,
                "disposition": "retired",
                "effect": "retire",
                "reason": "False owner attempting brand-new retired row.",
            }
        ],
        commit=False,
        write_owner=false_owner,
    )
    assert refused_false_owner.state == "refused"

    refused_fab = run_write(
        rows=[
            {
                "subject": DPD_FAKE,
                "disposition": "retired",
                "effect": "retire",
                "reason": "Fabricated dependent.",
            }
        ],
        commit=False,
    )
    assert refused_fab.state == "refused"

    loaded = MemoryState.load(memory_root)
    assert prewrite_retired_dependent_row(loaded, owner, dpd_id) is not None
    assert prewrite_retired_dependent_row(loaded, false_owner, dpd_id) is None
    loaded.put(
        "knowledge/history/261231-BMK-L999.json",
        {
            "schema": "ar-history/v1",
            "leaf": "261231-BMK-L999",
            "closed": False,
            "rows": [_record_row("ROW-AAA777", dpd_id, "retired", effect="retire", revision=1)],
        },
    )
    assert prewrite_retired_dependent_row(loaded, false_owner, dpd_id) is None
    req_retired = RowRequest(
        position=0,
        subject=dpd_id,
        disposition="retired",
        reason="Injected attempt.",
        items=(),
        covers=(),
        effect="retire",
        because=(),
        examined=(),
        considered=(),
        ref=None,
    )
    assert retired_dpd_revision(loaded, false_owner, dpd_id, req_retired) is None
    assert retired_dpd_revision(loaded, owner, dpd_id, req_retired) == orig_rev
