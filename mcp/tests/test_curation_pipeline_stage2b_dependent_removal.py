"""Exhaustive 80-state table parity, fail-closed deletion evidence, and E2E DPD-* retire tests.

Verifies the BUG-R118 contract end to end:
1. Exhaustive 80-state finite decision-table parity over ``decide_dependent_action`` matching the
   Bend2 formal proof targets (totality, retire iff deleted, canonical removal with zero
   ``confirmed`` injection, non-deleted refusal, deferred/stale soundness).
2. Worklist (``marks.changed_document_items``), obligations, markdown rendering, and gate
   predicate (``predicates.changed_document_open``) for deleted vs renamed vs live documents.
3. Fail-closed Git diff-tree (``--raw``), sparse ``--skip-worktree``, and confined ``lstat``
   checks rejecting symlinks, broken symlinks, deleted tracked symlinks, directories, parent
   symlink escapes, unreadable directories, renames, and unreadable Git state.
4. Stage 2B collection, canonical removal synthesis, authority re-check abort, spoofed ``remove``
   and mismatched ``retired`` rejection across Stage 2B and Stage 3 repair paths.
5. Real Git + ``build_for_request`` + Stage 2B ``run_stage2b`` + real ``write_knowledge`` +
   real MQC/KIC validation for fresh-link deletion, stale-link deletion, deferred deletion,
   rename+stale, and live edit.
"""

from __future__ import annotations

import itertools
import json
import os
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from agents_remember.application.curation_pipeline import config as _cfg
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.draft import HandoffDraft, ProvenanceLedger
from agents_remember.application.curation_pipeline.prompts import (
    StagePromptContext,
    build_stage2b_prompt,
)
from agents_remember.application.curation_pipeline.stage2 import closure as stage2_closure
from agents_remember.application.curation_pipeline.stage2 import (
    dependent_evidence as _de,
)
from agents_remember.application.curation_pipeline.stage2 import (
    dependent_removal as _dr,
)
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.curation_pipeline.stage2 import relations as stage2_relations
from agents_remember.application.curation_pipeline.stage2.knowledge import (
    Stage2Inputs,
    Stage2Result,
    exec_stage2_batch,
)
from agents_remember.application.curation_pipeline.stage2.relations import run_stage2b
from agents_remember.application.knowledge_curation_bundle.render_obligations_md import (
    render_obligations_markdown,
)
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleRequest,
    build_for_request,
)
from agents_remember.application.knowledge_currentness.observe import CodeTree, open_code_tree
from agents_remember.application.knowledge_gate.predicates import GateContext, changed_document_open
from agents_remember.application.knowledge_worklist.knowledge import KnowledgeSide
from agents_remember.application.knowledge_worklist.marks import (
    DeletedDocContext,
    changed_document_items,
)
from agents_remember.application.knowledge_writer.memory_state import Owner
from agents_remember.application.knowledge_writer.writer import WriteRequest, write_knowledge
from agents_remember.kernel.git_command import run_git
from agents_remember.memory.knowledge_index.build import IndexedRecord, ParsedTree
from agents_remember.memory_quality.knowledge_validator import (
    knowledge_tree_from_directory,
    knowledge_tree_from_git,
    validate_tree,
)
from agents_remember.memory_quality.knowledge_validator.trees import (
    code_tree_from_working_directory,
)
from agents_remember.models.curation_pipeline import LLMCallRequest, LLMCallResult
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
from agents_remember.models.knowledge_files.history import RecordRow
from agents_remember.models.knowledge_files.records import DependentRecord
from curation_pipeline_test_support import _make_cfg, _make_stage0, _ScriptedBackend
from knowledge_writer_test_support import commit_all, git
from test_knowledge_curation_bundle import World
from test_knowledge_worklist import ORIGIN
from test_knowledge_worklist import _init as init_repository

_LAYOUT = canonical_text({"schema": "ar-memory-layout/v2", "conversion": "1"})


class _CallbackBackend(_ScriptedBackend):
    """Scripted backend variant invoking a callback per JSON request."""

    def __init__(self, fn: Callable[[LLMCallRequest], dict[str, Any]]) -> None:
        super().__init__(replies=[])
        self._fn = fn

    def __enter__(self) -> _CallbackBackend:
        return self

    def complete_json(self, request: LLMCallRequest) -> LLMCallResult:
        self.requests.append(request)
        payload = self._fn(request)
        return LLMCallResult(
            ok=True,
            raw_text=json.dumps(payload),
            parsed_json=payload,
            prompt_tokens=100,
            completion_tokens=40,
            elapsed_seconds=0.01,
        )


def _blob(repo: Path, rev: str, path: str) -> str:
    return run_git(repo, ["rev-parse", f"{rev}:{path}"]).stdout.strip()


def _dependent_payload(
    record_id: str,
    document: str,
    stands_on: list[dict[str, Any]],
    commit: str,
    **extra: Any,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": "ar-dependent/v1",
        "id": record_id,
        "revision": extra.pop("revision", 1),
        "document": document,
        "stands_on": stands_on,
        "confirmed": {
            "task": "260101-OLD-L1",
            "role": "curator",
            "commit": commit,
            "statement": "Confirmed at base.",
        },
        "origin": ORIGIN,
    }
    if deferrals := extra.pop("deferrals", None):
        doc["deferrals"] = deferrals
    return doc


def _side(records: list[DependentRecord], label: str = "K_B") -> KnowledgeSide:
    parsed = ParsedTree()
    for rec in records:
        parsed.records[rec.id] = IndexedRecord(
            path=f"knowledge/dependents/{rec.id}-doc.json", record=rec
        )
    return KnowledgeSide(label=label, key="tree", converted=True, parsed=parsed, files={})


def _gate_ctx(row: RecordRow | None, candidate_records: list[DependentRecord]) -> Any:
    history = SimpleNamespace(
        row_about=lambda subject: row if row is not None and subject == row.subject else None
    )
    parsed = _side(candidate_records, label="K_C").parsed
    candidate = SimpleNamespace(
        revision=lambda subject: (
            parsed.records[subject].record.revision if subject in parsed.records else None
        ),
        parsed=parsed,
    )
    return cast(Any, SimpleNamespace(history=history, candidate=candidate, owner="261112-BUG-L118"))


def _record_row(
    subject: str, disposition: str, *, effect: str | None = None, revision: int = 1
) -> RecordRow:
    body: dict[str, Any] = {
        "id": "ROW-7K3F9Q",
        "subject": subject,
        "disposition": disposition,
        "reason": "Disposition recorded.",
        "items": (subject,),
        "revision": revision,
    }
    if effect is not None:
        body["effect"] = effect
    return RecordRow.model_validate(body)


def _init_git_code(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "test")
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return commit_all(root, "base")


# ---------------------------------------------------------------------------
# 1. Exhaustive 80-state finite decision-table parity (Bend2 proof mirror)
# ---------------------------------------------------------------------------


def _assert_retire_and_deleted_theorems(
    obs: _dr.DependentActionObs, dec: _dr.DependentActionDecision
) -> None:
    is_del = obs.document_state is _dr.DocumentState.DELETED
    is_ret = obs.action is _dr.DependentAction.RETIRE
    assert dec.emit_remove is (is_del and is_ret)
    if is_ret:
        assert dec.valid is is_del
        if is_del:
            assert (dec.inject_confirmed, dec.require_record_null, dec.require_record_present) == (
                False,
                True,
                False,
            )
            assert dec.required_disposition is _dr.RequiredDisposition.RETIRED
            assert dec.reason_code == ""
        else:
            assert dec.reason_code == "retire_requires_deleted_document"
    if is_del and not is_ret:
        assert dec.valid is False
        assert dec.reason_code == "deleted_document_requires_retire"
    if not is_del:
        assert dec.required_disposition is not _dr.RequiredDisposition.RETIRED


def _assert_non_deleted_action_theorems(
    obs: _dr.DependentActionObs, dec: _dr.DependentActionDecision
) -> None:
    st, act = obs.document_state, obs.action
    if act is _dr.DependentAction.SKIP_DEFERRED_UNEDITED:
        assert dec.valid is (st is _dr.DocumentState.LIVE and obs.deferred)
        if dec.valid:
            assert dec.require_record_null is True
            assert dec.inject_confirmed is False
            assert dec.required_disposition is _dr.RequiredDisposition.NONE
    elif act is _dr.DependentAction.REDEFER:
        assert dec.valid is (st is _dr.DocumentState.LIVE)
        if dec.valid:
            assert dec.inject_confirmed is False
            assert dec.required_disposition is _dr.RequiredDisposition.DEFERRED_OR_RE_DEFERRED
        elif st in (_dr.DocumentState.EDITED, _dr.DocumentState.RENAMED):
            assert dec.reason_code == "redefer_forbidden_on_edited_document"
        elif st is _dr.DocumentState.UNKNOWN:
            assert dec.reason_code == "redefer_forbidden_on_unknown_document"
    elif act is _dr.DependentAction.CONFIRM and st is not _dr.DocumentState.DELETED:
        needs_rec = st is not _dr.DocumentState.LIVE or (obs.stale and not obs.deferred)
        exp_disp = (
            _dr.RequiredDisposition.CHANGED
            if needs_rec
            else _dr.RequiredDisposition.CHANGED_OR_NO_IMPACT
        )
        assert (dec.valid, dec.emit_remove, dec.inject_confirmed, dec.require_record_present) == (
            True,
            False,
            True,
            needs_rec,
        )
        assert dec.required_disposition is exp_disp


def test_decide_dependent_action_exhaustive_80_states() -> None:
    """Exhaustive 5 x 2 x 2 x 4 = 80 state parity check matching Bend2 proof theorems."""
    seen = 0
    for state, deferred, stale in itertools.product(
        _dr.DocumentState, (False, True), (False, True)
    ):
        valid_actions: list[_dr.DependentAction] = []
        for action in _dr.DependentAction:
            seen += 1
            obs = _dr.DependentActionObs(state, deferred, stale, action)
            dec = _dr.decide_dependent_action(obs)
            if dec.valid:
                valid_actions.append(action)
            else:
                assert _dr.dependent_action_error_message("DPD-TEST01", obs, dec.reason_code)
            _assert_retire_and_deleted_theorems(obs, dec)
            _assert_non_deleted_action_theorems(obs, dec)
        if state is _dr.DocumentState.DELETED:
            assert valid_actions == [_dr.DependentAction.RETIRE]
        else:
            assert _dr.DependentAction.CONFIRM in valid_actions
    assert seen == 80


def test_canonical_removal_spoof_detection_and_state_extraction() -> None:
    """Canonical removal carries no confirmed/extra keys; spoofed remove & state helpers work."""
    canon = _dr.canonical_dependent_removal("DPD-AAA111")
    assert canon == {
        "id": "DPD-AAA111",
        "key": "DPD-AAA111",
        "kind": "dependent",
        "remove": True,
        "fields": {},
    }
    assert _dr.is_canonical_dependent_removal(canon, "DPD-AAA111") is True
    assert _dr.is_canonical_dependent_removal(canon, "DPD-OTHER1") is False
    assert (
        _dr.is_canonical_dependent_removal(
            {**canon, "fields": {"confirmed": {"task": "L1"}}}, "DPD-AAA111"
        )
        is False
    )
    assert _dr.is_canonical_dependent_removal({**canon, "extra": 1}, "DPD-AAA111") is False
    assert _dr.is_canonical_dependent_removal({**canon, "remove": False}, "DPD-AAA111") is False

    assert _dr.has_spoofed_remove({"id": "DPD-1", "remove": True, "fields": {}}) is True
    assert _dr.has_spoofed_remove({"id": "DPD-1", "remove": False, "fields": {}}) is True
    assert _dr.has_spoofed_remove({"id": "DPD-1", "fields": {"remove": True}}) is True
    assert _dr.has_spoofed_remove({"id": "DPD-1", "fields": {"document": "docs/a.md"}}) is False

    assert _dr.item_document_state({"document_state": "deleted"}) is _dr.DocumentState.DELETED
    assert _dr.item_document_state({"document_state": "bogus"}) is _dr.DocumentState.UNKNOWN
    assert _dr.item_document_state({"document_deleted": True}) is _dr.DocumentState.DELETED
    assert _dr.item_document_state({"document_renamed": True}) is _dr.DocumentState.RENAMED
    assert _dr.item_document_state({"document_edited": True}) is _dr.DocumentState.EDITED
    assert _dr.item_document_state({"document_deleted": None}) is _dr.DocumentState.UNKNOWN
    assert _dr.item_document_state({}) is _dr.DocumentState.LIVE


# ---------------------------------------------------------------------------
# 2. Worklist marks, obligations markdown, and gate predicate
# ---------------------------------------------------------------------------


def test_marks_and_gate_predicate_deleted_vs_renamed_vs_directory_shadow() -> None:
    """Marks raise deleted doc while DPD exists, omit once removed; gate rejects confirm."""
    links = [{"kind": "file", "path": "a.py", "blob": "a" * 40}]
    dep_del = DependentRecord.model_validate(
        _dependent_payload("DPD-AA1111", "docs/gone.md", links, "c" * 40)
    )
    dep_ren = DependentRecord.model_validate(
        _dependent_payload("DPD-BB2222", "docs/old.md", links, "c" * 40)
    )
    dep_dir = DependentRecord.model_validate(
        _dependent_payload("DPD-CC3333", "docs/dirshadow", links, "c" * 40)
    )
    base_side = _side([dep_del, dep_ren, dep_dir], label="K_B")
    cand_still = _side([dep_del, dep_ren, dep_dir], label="K_C")
    cand_removed = _side([dep_ren, dep_dir], label="K_C")
    cand_files = {"docs/new.md": "b" * 40, "docs/dirshadow/child.md": "d" * 40}

    items = changed_document_items(
        base_side,
        ["docs/gone.md", "docs/new.md", "docs/dirshadow"],
        candidate_files=cand_files,
        renamed={"docs/old.md": "docs/new.md"},
        deleted=DeletedDocContext(
            candidate_memory=cand_still,
            deleted_paths=frozenset({"docs/gone.md", "docs/dirshadow"}),
        ),
    )
    by_subj = {it["subject"]: it for it in items}
    assert set(by_subj) == {"DPD-AA1111", "DPD-BB2222"}
    assert by_subj["DPD-AA1111"]["facts"]["document"] == "docs/gone.md"
    assert by_subj["DPD-AA1111"]["facts"]["documentDeleted"] is True
    assert by_subj["DPD-BB2222"]["facts"]["document"] == "docs/new.md"
    assert "documentDeleted" not in by_subj["DPD-BB2222"]["facts"]
    assert "DPD-CC3333" not in by_subj

    items_after = changed_document_items(
        base_side,
        ["docs/gone.md", "docs/new.md", "docs/dirshadow"],
        candidate_files=cand_files,
        renamed={"docs/old.md": "docs/new.md"},
        deleted=DeletedDocContext(
            candidate_memory=cand_removed,
            deleted_paths=frozenset({"docs/gone.md", "docs/dirshadow"}),
        ),
    )
    assert [it["subject"] for it in items_after] == ["DPD-BB2222"]

    del_item = by_subj["DPD-AA1111"]
    fresh_confirm = DependentRecord.model_validate(
        {
            **_dependent_payload("DPD-AA1111", "docs/gone.md", links, "d" * 40),
            "confirmed": {
                "task": "261112-BUG-L118",
                "role": "curator",
                "commit": "d" * 40,
                "statement": "Tried to confirm a deleted doc.",
            },
        }
    )
    refusal = changed_document_open(
        del_item, _gate_ctx(_record_row("DPD-AA1111", "changed", effect="clarify"), [fresh_confirm])
    )
    assert refusal is not None and "deleted" in refusal
    retired_present = changed_document_open(
        del_item, _gate_ctx(_record_row("DPD-AA1111", "retired", effect="retire"), [dep_del])
    )
    assert retired_present is not None and "still exists in K_C" in retired_present
    assert (
        changed_document_open(
            del_item, _gate_ctx(_record_row("DPD-AA1111", "retired", effect="retire"), [])
        )
        is None
    )
    assert (
        changed_document_open(
            del_item, _gate_ctx(_record_row("DPD-AA1111", "changed", effect="clarify"), [])
        )
        is not None
    )

    rendered = "\n".join(
        render_obligations_markdown(
            {
                "obligations": {
                    "worklistItems": [
                        {
                            "id": del_item["id"],
                            "kind": "changed_document",
                            "subject": "DPD-AA1111",
                            "facts": del_item["facts"],
                            "action": "remove + retired",
                        }
                    ]
                }
            }
        )
    )
    assert "[deleted]" in rendered and "docs/gone.md" in rendered


# ---------------------------------------------------------------------------
# 3. Fail-closed filesystem, symlink, sparse, and Git deletion evidence
# ---------------------------------------------------------------------------


def test_classify_dependent_document_deletions_live_and_rename(tmp_path: Path) -> None:
    """Committed/uncommitted deletions -> DELETED; live/edited/renamed never DELETED."""
    repo_del = tmp_path / "repo_del"
    base_del = _init_git_code(
        repo_del,
        {"docs/committed.md": "# a\n", "docs/uncommitted.md": "# b\n", "docs/live.md": "# c\n"},
    )
    git(repo_del, "rm", "-q", "docs/committed.md")
    commit_all(repo_del, "delete committed")
    (repo_del / "docs" / "uncommitted.md").unlink()
    ev_del = _de.scan_code_deletion_evidence(repo_del, base_del, {})
    assert _de.classify_dependent_document("docs/committed.md", repo_del, ev_del) == (
        _dr.DocumentState.DELETED,
        "docs/committed.md",
    )
    assert _de.classify_dependent_document("docs/uncommitted.md", repo_del, ev_del) == (
        _dr.DocumentState.DELETED,
        "docs/uncommitted.md",
    )
    assert _de.classify_dependent_document("docs/live.md", repo_del, ev_del) == (
        _dr.DocumentState.LIVE,
        "docs/live.md",
    )
    assert _de.classify_dependent_document(
        "docs/live.md", repo_del, ev_del, hints=(True, False)
    ) == (_dr.DocumentState.EDITED, "docs/live.md")

    repo_ren = tmp_path / "repo_ren"
    base_ren = _init_git_code(
        repo_ren, {"docs/old.md": "# Long unique doc content for rename\n" * 4}
    )
    git(repo_ren, "mv", "docs/old.md", "docs/new.md")
    commit_all(repo_ren, "rename")
    ev_ren = _de.scan_code_deletion_evidence(repo_ren, base_ren, {})
    assert _de.classify_dependent_document("docs/old.md", repo_ren, ev_ren) == (
        _dr.DocumentState.RENAMED,
        "docs/new.md",
    )
    assert _de.classify_dependent_document(
        "docs/new.md", repo_ren, ev_ren, recorded_doc="docs/old.md"
    ) == (_dr.DocumentState.RENAMED, "docs/new.md")


def test_classify_dependent_document_symlinks_dirs_and_escapes(tmp_path: Path) -> None:
    """Symlinks, broken symlinks, deleted tracked symlinks, dirs, and escapes -> UNKNOWN."""
    repo_nr = tmp_path / "repo_nonreg"
    base_nr = _init_git_code(
        repo_nr,
        {
            "docs/sym.md": "# s\n",
            "docs/broken.md": "# b\n",
            "docs/as_dir.md": "# d\n",
            "docs/target.md": "# t\n",
        },
    )
    (repo_nr / "docs" / "sym.md").unlink()
    (repo_nr / "docs" / "sym.md").symlink_to("target.md")
    (repo_nr / "docs" / "broken.md").unlink()
    (repo_nr / "docs" / "broken.md").symlink_to("does-not-exist.md")
    (repo_nr / "docs" / "as_dir.md").unlink()
    (repo_nr / "docs" / "as_dir.md").mkdir()
    ev_nr = _de.scan_code_deletion_evidence(repo_nr, base_nr, {})
    for rel in ("docs/sym.md", "docs/broken.md", "docs/as_dir.md"):
        assert _de.classify_dependent_document(rel, repo_nr, ev_nr)[0] is _dr.DocumentState.UNKNOWN

    repo_ds = tmp_path / "repo_delsym"
    repo_ds.mkdir()
    git(repo_ds, "init", "-q", "-b", "main")
    git(repo_ds, "config", "user.email", "test@example.invalid")
    git(repo_ds, "config", "user.name", "test")
    (repo_ds / "docs").mkdir()
    (repo_ds / "docs" / "real.md").write_text("# real\n", encoding="utf-8")
    (repo_ds / "docs" / "link.md").symlink_to("real.md")
    base_ds = commit_all(repo_ds, "base with symlink")
    git(repo_ds, "rm", "-q", "docs/link.md")
    commit_all(repo_ds, "delete symlink")
    ev_ds = _de.scan_code_deletion_evidence(repo_ds, base_ds, {})
    assert (
        _de.classify_dependent_document("docs/link.md", repo_ds, ev_ds)[0]
        is _dr.DocumentState.UNKNOWN
    )

    repo_esc = tmp_path / "repo_esc"
    outside = tmp_path / "outside_docs"
    outside.mkdir()
    base_esc = _init_git_code(repo_esc, {"docs/a.md": "# a\n"})
    (repo_esc / "docs" / "a.md").unlink()
    (repo_esc / "docs").rmdir()
    (repo_esc / "docs").symlink_to(outside)
    ev_esc = _de.scan_code_deletion_evidence(repo_esc, base_esc, {})
    assert (
        _de.classify_dependent_document("docs/a.md", repo_esc, ev_esc)[0]
        is _dr.DocumentState.UNKNOWN
    )


def test_classify_dependent_document_sparse_unreadable_and_chmod(tmp_path: Path) -> None:
    """Git sparse skip-worktree, unreadable base ref, and chmod 0o000 parent -> UNKNOWN."""
    repo_sp = tmp_path / "repo_sparse"
    base_sp = _init_git_code(repo_sp, {"docs/sparse.md": "# sparse\n", "src/a.py": "x = 1\n"})
    git(repo_sp, "update-index", "--skip-worktree", "docs/sparse.md")
    (repo_sp / "docs" / "sparse.md").unlink()
    ev_sp = _de.scan_code_deletion_evidence(repo_sp, base_sp, {})
    assert "docs/sparse.md" in ev_sp.sparse_skip_paths
    assert (
        _de.classify_dependent_document("docs/sparse.md", repo_sp, ev_sp)[0]
        is _dr.DocumentState.UNKNOWN
    )

    ev_bad = _de.scan_code_deletion_evidence(repo_sp, "deadbeef" * 5, {})
    assert ev_bad.git_unreadable is True
    assert (
        _de.classify_dependent_document("docs/sparse.md", repo_sp, ev_bad)[0]
        is _dr.DocumentState.UNKNOWN
    )
    assert (
        _de.classify_dependent_document("src/a.py", repo_sp, ev_bad)[0] is _dr.DocumentState.UNKNOWN
    )

    if os.geteuid() != 0:
        repo_perm = tmp_path / "repo_perm"
        base_perm = _init_git_code(repo_perm, {"locked/doc.md": "# locked\n"})
        locked_dir = repo_perm / "locked"
        os.chmod(locked_dir, 0o000)
        try:
            ev_perm = _de.scan_code_deletion_evidence(repo_perm, base_perm, {})
            assert (
                _de.classify_dependent_document("locked/doc.md", repo_perm, ev_perm)[0]
                is _dr.DocumentState.UNKNOWN
            )
        finally:
            os.chmod(locked_dir, 0o755)


# ---------------------------------------------------------------------------
# 4. Stage 2B collection, canonical removal, authority re-check, & spoof blocks
# ---------------------------------------------------------------------------


def test_stage2b_collection_preserves_rename_discovers_fresh_deletion_and_omits_removed(
    tmp_path: Path,
) -> None:
    """Fresh-link deletion collected, rename preserved over stale entry, already-removed omitted."""
    cfg = _make_cfg(tmp_path)
    base_commit = _init_git_code(
        cfg.code_root,
        {
            "docs/fresh_gone.md": "# fresh gone\n",
            "docs/old_name.md": "# Unique content to trigger git rename detection cleanly\n" * 4,
            "docs/still_live.md": "# live\n",
            "docs/already_gone.md": "# already gone\n",
        },
    )
    git(cfg.code_root, "rm", "-q", "docs/fresh_gone.md", "docs/already_gone.md")
    git(cfg.code_root, "mv", "docs/old_name.md", "docs/new_name.md")
    commit_all(cfg.code_root, "delete and rename")

    dep_dir = cfg.memory_root / "knowledge" / "dependents"
    dep_dir.mkdir(parents=True, exist_ok=True)
    for rid, doc in (
        ("DPD-FRESH1", "docs/fresh_gone.md"),
        ("DPD-RENAM1", "docs/old_name.md"),
        ("DPD-LIVE01", "docs/still_live.md"),
    ):
        (dep_dir / f"{rid}-doc.json").write_text(
            canonical_text(_dependent_payload(rid, doc, [], base_commit)), encoding="utf-8"
        )

    bundle: dict[str, Any] = {
        "obligations": {
            "worklistItems": [
                {
                    "kind": "changed_document",
                    "subject": "DPD-RENAM1",
                    "facts": {
                        "document": "docs/new_name.md",
                        "recordedDocument": "docs/old_name.md",
                    },
                },
                {
                    "kind": "changed_document",
                    "subject": "DPD-GONE01",
                    "facts": {
                        "document": "docs/already_gone.md",
                        "recordedDocument": "docs/already_gone.md",
                        "documentDeleted": True,
                    },
                },
            ],
            "touchedStaleDependents": [
                {
                    "recordId": "DPD-RENAM1",
                    "document": "docs/old_name.md",
                    "stalenessState": "stale",
                }
            ],
        }
    }
    stage0 = replace(
        _make_stage0(bundle=bundle),
        base_commit=base_commit,
        changed_files=["docs/fresh_gone.md", "docs/new_name.md", "docs/already_gone.md"],
    )
    ws = _de.DependentWorkspaceInputs(
        cfg.code_root,
        cfg.memory_root,
        stage0.base_commit,
        stage0.file_diffs,
        bundle,
        stage0.changed_files,
    )
    collected = _de.collect_dependent_candidates(
        ws, bundle["obligations"]["worklistItems"], lambda _m, _d: []
    )
    by_id = {it["id"]: it for it in collected}
    assert set(by_id) == {"DPD-FRESH1", "DPD-RENAM1"}
    assert (
        by_id["DPD-FRESH1"]["document_state"],
        by_id["DPD-FRESH1"]["document_deleted"],
        by_id["DPD-FRESH1"]["document_edited"],
    ) == ("deleted", True, False)
    assert (
        by_id["DPD-RENAM1"]["document"],
        by_id["DPD-RENAM1"]["document_state"],
        by_id["DPD-RENAM1"]["document_deleted"],
        by_id["DPD-RENAM1"]["document_edited"],
    ) == ("docs/new_name.md", "renamed", False, True)
    assert "DPD-GONE01" not in by_id

    prompt = build_stage2b_prompt(
        "dependents",
        [by_id["DPD-FRESH1"]],
        StagePromptContext(leaf_id="L118", task_doc_ref="t/118.json"),
    )
    assert "document_deleted" in prompt and "`retire`" in prompt and '"record":null' in prompt

    assert _de.authorized_deleted_dependent_ids(ws) == frozenset({"DPD-FRESH1", "DPD-GONE01"})
    (cfg.code_root / "docs" / "fresh_gone.md").write_text("# restored\n", encoding="utf-8")
    assert _de.verify_dependent_removal_authority(by_id["DPD-FRESH1"], ws) is False


def test_spoofed_remove_and_mismatched_retired_rejected_across_stage2b_and_stage3() -> None:
    """Defense-in-depth blocks spoofed remove and mismatched retired in Stage 2B and Stage 3."""
    san_rem = stage2_closure.sanitize_dependent_record(
        {
            "id": "DPD-FRESH1",
            "kind": "dependent",
            "remove": True,
            "fields": {"confirmed": {"x": 1}},
        },
        "DPD-FRESH1",
        "docs/fresh_gone.md",
        leaf_id="L118",
    )
    assert san_rem == _dr.canonical_dependent_removal("DPD-FRESH1")
    assert "confirmed" not in san_rem["fields"]

    spoof_confirm = {
        "action": "confirm",
        "record": {
            "id": "DPD-LIVE01",
            "key": "DPD-LIVE01",
            "kind": "dependent",
            "remove": True,
            "fields": {},
        },
        "history_row": {"disposition": "changed", "effect": "clarify", "reason": "spoof"},
    }
    err_dep = stage2_relations._validate_dependent_reply(
        {"id": "DPD-LIVE01", "document_state": "live", "document_edited": False}, spoof_confirm
    )
    assert err_dep is not None and "spoofed_dependent_remove" in err_dep

    err_gen_rm = stage2_relations._validate_generic_reply(
        {"id": "DEC-1", "kind": "reconsideration_candidate"},
        {
            "records": [{"id": "DPD-LIVE01", "kind": "dependent", "remove": True, "fields": {}}],
            "history_rows": [{"subject": "DEC-1", "disposition": "no_impact", "reason": "ok"}],
        },
    )
    assert err_gen_rm is not None and "spoofed_dependent_remove" in err_gen_rm

    err_gen_ret = stage2_relations._validate_generic_reply(
        {"id": "DPD-LIVE01", "kind": "touched_record"},
        {
            "records": [],
            "history_rows": [
                {
                    "subject": "DPD-LIVE01",
                    "disposition": "retired",
                    "effect": "retire",
                    "reason": "spoofed generic retire",
                }
            ],
        },
    )
    assert err_gen_ret is not None and "mismatched_retired_dependent_row" in err_gen_ret

    bounds = _dr.DependentRemovalBounds(
        authorized=frozenset({"DPD-FRESH1"}), already_removed=frozenset()
    )
    unauth_patch = {
        "upsert_records": [_dr.canonical_dependent_removal("DPD-LIVE01")],
        "upsert_history": [
            {"subject": "DPD-LIVE01", "disposition": "retired", "effect": "retire", "reason": "no"}
        ],
    }
    errs_unauth = stage2_dtos.validate_patch_pre(unauth_patch, dep_bounds=bounds)
    assert any("spoofed_dependent_remove" in e for e in errs_unauth)
    assert any("mismatched_retired_dependent_row" in e for e in errs_unauth)

    non_canon_patch = {
        "upsert_records": [
            {
                "id": "DPD-FRESH1",
                "key": "DPD-FRESH1",
                "kind": "dependent",
                "remove": True,
                "fields": {"confirmed": {"task": "L118"}},
            }
        ],
        "upsert_history": [
            {"subject": "DPD-FRESH1", "disposition": "retired", "effect": "retire", "reason": "bad"}
        ],
    }
    assert any(
        "invalid_dependent_remove_shape" in e
        for e in stage2_dtos.validate_patch_pre(non_canon_patch, dep_bounds=bounds)
    )

    good_patch = {
        "upsert_records": [_dr.canonical_dependent_removal("DPD-FRESH1")],
        "upsert_history": [
            {
                "subject": "DPD-FRESH1",
                "disposition": "retired",
                "effect": "retire",
                "reason": "Tracked document deleted.",
            }
        ],
    }
    assert stage2_dtos.validate_patch_pre(good_patch, dep_bounds=bounds) == []


def test_authority_recheck_aborts_stage2b_if_deleted_file_reappears(tmp_path: Path) -> None:
    """If a deleted document reappears before emission, _run_dependents aborts fail-closed."""
    cfg = _make_cfg(tmp_path)
    base_commit = _init_git_code(cfg.code_root, {"docs/gone.md": "# gone\n"})
    git(cfg.code_root, "rm", "-q", "docs/gone.md")
    commit_all(cfg.code_root, "delete")
    dep_dir = cfg.memory_root / "knowledge" / "dependents"
    dep_dir.mkdir(parents=True, exist_ok=True)
    (dep_dir / "DPD-RACE01-gone.json").write_text(
        canonical_text(_dependent_payload("DPD-RACE01", "docs/gone.md", [], base_commit)),
        encoding="utf-8",
    )
    stage0 = replace(
        _make_stage0(bundle={}), base_commit=base_commit, changed_files=["docs/gone.md"]
    )

    def _racy_reply(_req: LLMCallRequest) -> dict[str, Any]:
        (cfg.code_root / "docs").mkdir(parents=True, exist_ok=True)
        (cfg.code_root / "docs" / "gone.md").write_text("# reappeared\n", encoding="utf-8")
        return {
            "items": [
                {
                    "id": "DPD-RACE01",
                    "action": "retire",
                    "record": None,
                    "history_row": {
                        "subject": "DPD-RACE01",
                        "disposition": "retired",
                        "effect": "retire",
                        "reason": "Retired after deletion.",
                    },
                }
            ]
        }

    client = BatchModelClient(backend=_CallbackBackend(_racy_reply), system_prompt="sys")
    inp = Stage2Inputs(cfg, stage0, {}, client, HandoffDraft(), ProvenanceLedger())
    pctx = StagePromptContext(leaf_id="L118", task_doc_ref="t/118.json")
    with pytest.raises(_cfg.HarnessAbort) as exc_info:
        run_stage2b(inp, Stage2Result(), pctx, exec_stage2_batch)
    assert exc_info.value.stop_reason is _cfg.StopReason.GATE_FAILED
    assert "removal authority failed recheck" in str(exc_info.value)


# ---------------------------------------------------------------------------
# 5. Real Git + Bundle + Stage 2B + write_knowledge + MQC + KIC End-to-End
# ---------------------------------------------------------------------------


def _build_e2e_world(tmp_path: Path) -> tuple[World, str, str, str]:
    world = World(
        root=tmp_path / "world",
        code=tmp_path / "world" / "code",
        memory=tmp_path / "world" / "memory",
    )
    init_repository(world.code)
    init_repository(world.memory)
    base_commit = world.code_commit(
        {
            "src/stable.py": "def stable():\n    return 1\n",
            "src/changing.py": "def changing():\n    return 1\n",
            "docs/fresh.md": "# Fresh doc\n",
            "docs/stale.md": "# Stale doc\n",
            "docs/deferred.md": "# Deferred doc\n",
            "docs/old_renamed.md": "# Unique long content for rename detection across commits\n"
            * 4,
            "docs/live_edited.md": "# Live doc v1\n",
        }
    )
    stable_b = _blob(world.code, base_commit, "src/stable.py")
    changing_b = _blob(world.code, base_commit, "src/changing.py")
    git(world.code, "rm", "-q", "docs/fresh.md", "docs/stale.md", "docs/deferred.md")
    git(world.code, "mv", "docs/old_renamed.md", "docs/new_renamed.md")
    (world.code / "src" / "changing.py").write_text(
        "def changing():\n    return 2\n", encoding="utf-8"
    )
    (world.code / "docs" / "live_edited.md").write_text("# Live doc v2\n", encoding="utf-8")
    cand_commit = commit_all(world.code, "candidate changes")

    deferral = [
        {
            "id": "DFR-AA11BB",
            "passage": "Overview section",
            "reason": "Waiting on doc sweep.",
            "condition": {"task": "261112-BUG-L119"},
            "owner": "curator",
            "createdAt": "2026-12-31T00:00:00Z",
            "createdByLeaf": "260101-OLD-L1",
        }
    ]
    mem_base = world.memory_commit(
        {
            LAYOUT_MARKER_PATH: _LAYOUT,
            "knowledge/dependents/DPD-AA1111-fresh.json": canonical_text(
                _dependent_payload(
                    "DPD-AA1111",
                    "docs/fresh.md",
                    [{"kind": "file", "path": "src/stable.py", "blob": stable_b}],
                    base_commit,
                )
            ),
            "knowledge/dependents/DPD-BB2222-stale.json": canonical_text(
                _dependent_payload(
                    "DPD-BB2222",
                    "docs/stale.md",
                    [{"kind": "file", "path": "src/changing.py", "blob": changing_b}],
                    base_commit,
                )
            ),
            "knowledge/dependents/DPD-CC3333-deferred.json": canonical_text(
                _dependent_payload(
                    "DPD-CC3333",
                    "docs/deferred.md",
                    [{"kind": "file", "path": "src/stable.py", "blob": stable_b}],
                    base_commit,
                    deferrals=deferral,
                )
            ),
            "knowledge/dependents/DPD-DD4444-renamed.json": canonical_text(
                _dependent_payload(
                    "DPD-DD4444",
                    "docs/old_renamed.md",
                    [{"kind": "file", "path": "src/changing.py", "blob": changing_b}],
                    base_commit,
                )
            ),
            "knowledge/dependents/DPD-EE5555-live.json": canonical_text(
                _dependent_payload(
                    "DPD-EE5555",
                    "docs/live_edited.md",
                    [{"kind": "file", "path": "src/stable.py", "blob": stable_b}],
                    base_commit,
                )
            ),
        },
        base_commit,
    )
    return world, base_commit, cand_commit, mem_base


def _e2e_stage2b_reply(items_by_id: dict[str, dict[str, Any]]) -> dict[str, Any]:
    out = []
    for did, it in items_by_id.items():
        if it.get("document_deleted"):
            out.append(
                {
                    "id": did,
                    "action": "retire",
                    "record": None,
                    "history_row": {
                        "subject": did,
                        "disposition": "retired",
                        "effect": "retire",
                        "reason": f"Retired {did} because its tracked document was deleted.",
                    },
                }
            )
            continue
        fields: dict[str, Any] = {
            "document": it["document"],
            "confirmed": {"statement": f"Confirmed {did} against updated code."},
        }
        out.append(
            {
                "id": did,
                "action": "confirm",
                "record": {"key": did, "kind": "dependent", "id": did, "fields": fields},
                "history_row": {
                    "subject": did,
                    "disposition": "changed",
                    "effect": "clarify",
                    "reason": f"Confirmed {did} at updated document path.",
                },
            }
        )
    return {"items": out}


def _run_e2e_stage2b_write(e2e: SimpleNamespace) -> tuple[HandoffDraft, Stage2Result]:
    world, cfg, stage0, bundle, ws, leaf_id = (
        e2e.world,
        e2e.cfg,
        e2e.stage0,
        e2e.bundle,
        e2e.ws,
        e2e.leaf_id,
    )
    collected = {
        it["id"]: it
        for it in _de.collect_dependent_candidates(
            ws, bundle["obligations"]["worklistItems"], lambda _m, _d: []
        )
    }
    for forbidden_act in ("skip_deferred_unedited", "redefer", "confirm"):
        err = stage2_relations._validate_dependent_reply(
            collected["DPD-CC3333"], {"action": forbidden_act, "record": None, "history_row": None}
        )
        assert err is not None and "deleted_document_requires_retire" in err
    draft, prov, res2b = HandoffDraft(), ProvenanceLedger(), Stage2Result()
    client = BatchModelClient(
        backend=_CallbackBackend(
            lambda req: _e2e_stage2b_reply(
                {did: it for did, it in collected.items() if did in req.user_prompt}
            )
        ),
        system_prompt="sys",
    )
    pctx = StagePromptContext(leaf_id=leaf_id, task_doc_ref="t/118.json")
    run_stage2b(
        Stage2Inputs(cfg, stage0, bundle, client, draft, prov), res2b, pctx, exec_stage2_batch
    )
    assert {k: v["action"] for k, v in res2b.dependent_outcomes.items()} == {
        "DPD-AA1111": "retire",
        "DPD-BB2222": "retire",
        "DPD-CC3333": "retire",
        "DPD-DD4444": "confirm",
        "DPD-EE5555": "confirm",
    }
    recs_by_id = {r["id"]: r for r in draft.records}
    for rid in ("DPD-AA1111", "DPD-BB2222", "DPD-CC3333"):
        assert recs_by_id[rid] == _dr.canonical_dependent_removal(rid)
    write_result = write_knowledge(
        WriteRequest(
            memory_root=world.memory,
            code_root=world.code,
            owner=Owner(task="261112-BUG", kind="leaf", id=leaf_id),
            handoff_path="handoff.json",
            document={
                "records": list(draft.records),
                "entries": list(draft.entries),
                "history": list(draft.history),
            },
            commit=True,
            worklist={"schema": "ar-worklist/v1", "items": []},
        )
    )
    assert write_result.state == "written", (write_result.problems, write_result.violations)
    for fname in ("DPD-AA1111-fresh.json", "DPD-BB2222-stale.json", "DPD-CC3333-deferred.json"):
        assert not (world.memory / "knowledge" / "dependents" / fname).exists()
    renamed_stored = json.loads(
        (world.memory / "knowledge" / "dependents" / "DPD-DD4444-renamed.json").read_text("utf-8")
    )
    assert renamed_stored["document"] == "docs/new_renamed.md"
    return draft, res2b


def _assert_e2e_post_write_gates(e2e: SimpleNamespace) -> None:
    world, cfg, stage0, bundle, ws, wl_changed, leaf_id = (
        e2e.world,
        e2e.cfg,
        e2e.stage0,
        e2e.bundle,
        e2e.ws,
        e2e.wl_changed,
        e2e.leaf_id,
    )
    base_commit, cand_commit, mem_base = e2e.commits
    cand_tree = knowledge_tree_from_directory(world.memory)
    base_tree = knowledge_tree_from_git(world.memory, mem_base)
    code_tree = code_tree_from_working_directory(world.code)
    mqc = validate_tree(cand_tree, bases=[base_tree], code=code_tree)
    assert mqc.refusals == (), mqc.refusals
    kic = validate_tree(cand_tree, bases=[], code=code_tree)
    assert kic.refusals == (), kic.refusals
    mem_cand = commit_all(world.memory, "stage2b candidate write")
    post_built, _ = build_for_request(
        BundleRequest(
            code_repository=world.code,
            base=base_commit,
            candidate=cand_commit,
            memory_repository=world.memory,
            memory_base=mem_base,
            memory_candidate=mem_cand,
            owner=leaf_id,
        )
    )
    post_subjects = {
        w["subject"]
        for w in post_built.document["obligations"]["worklistItems"]
        if w["kind"] == "changed_document"
    }
    assert post_subjects == {"DPD-DD4444", "DPD-EE5555"}
    post_collected = {
        it["id"]
        for it in _de.collect_dependent_candidates(
            ws, bundle["obligations"]["worklistItems"], lambda _m, _d: []
        )
    }
    assert post_collected.isdisjoint({"DPD-AA1111", "DPD-BB2222", "DPD-CC3333"})
    post_side = KnowledgeSide.from_tree("K_C", mem_cand, cand_tree)
    leaf_hist = next(h for h in post_side.parsed.history_files.values() if h.owner_id == leaf_id)
    gate_ctx = GateContext(
        owner=leaf_id,
        history=leaf_hist,
        candidate=post_side,
        code=open_code_tree(CodeTree(world.code, cand_commit)),
    )
    for rid, item in wl_changed.items():
        assert changed_document_open(item, gate_ctx) is None, rid
    fake_ctx = SimpleNamespace(
        cfg=SimpleNamespace(
            code_root=cfg.code_root, memory_root=cfg.memory_root, contract_path=None
        ),
        stage0=stage0,
        stage1=SimpleNamespace(post_stage1_bundle=post_built.document),
    )
    s3_bounds = _de.stage3_dep_removal_bounds(fake_ctx)
    assert s3_bounds.authorized == frozenset({"DPD-AA1111", "DPD-BB2222", "DPD-CC3333"})
    assert s3_bounds.already_removed == frozenset({"DPD-AA1111", "DPD-BB2222", "DPD-CC3333"})


def test_e2e_stage2b_real_git_bundle_write_handoff_mqc_kic(tmp_path: Path) -> None:
    """Full E2E: fresh deletion, stale deletion, deferred deletion, rename+stale, live edit."""
    world, base_commit, cand_commit, mem_base = _build_e2e_world(tmp_path)
    leaf_id = "261112-BUG-L118"
    built, _ = build_for_request(
        BundleRequest(
            code_repository=world.code,
            base=base_commit,
            candidate=cand_commit,
            memory_repository=world.memory,
            memory_base=mem_base,
            memory_candidate=mem_base,
            owner=leaf_id,
        )
    )
    bundle = built.document
    wl_changed = {
        w["subject"]: w
        for w in bundle["obligations"]["worklistItems"]
        if w["kind"] == "changed_document"
    }
    assert set(wl_changed) == {"DPD-AA1111", "DPD-BB2222", "DPD-CC3333", "DPD-DD4444", "DPD-EE5555"}
    for rid in ("DPD-AA1111", "DPD-BB2222", "DPD-CC3333"):
        assert wl_changed[rid]["facts"]["documentDeleted"] is True
    assert wl_changed["DPD-DD4444"]["facts"]["document"] == "docs/new_renamed.md"
    assert "documentDeleted" not in wl_changed["DPD-DD4444"]["facts"]
    cfg = replace(_make_cfg(tmp_path / "pipe"), code_root=world.code, memory_root=world.memory)
    stage0 = replace(
        _make_stage0(bundle=bundle),
        leaf_id=leaf_id,
        base_commit=base_commit,
        changed_files=[
            "src/changing.py",
            "docs/fresh.md",
            "docs/stale.md",
            "docs/deferred.md",
            "docs/new_renamed.md",
            "docs/live_edited.md",
        ],
    )
    ws = _de.DependentWorkspaceInputs(
        world.code, world.memory, base_commit, stage0.file_diffs, bundle, stage0.changed_files
    )
    e2e = SimpleNamespace(
        world=world,
        commits=(base_commit, cand_commit, mem_base),
        cfg=cfg,
        stage0=stage0,
        bundle=bundle,
        ws=ws,
        wl_changed=wl_changed,
        leaf_id=leaf_id,
    )
    _run_e2e_stage2b_write(e2e)
    _assert_e2e_post_write_gates(e2e)
