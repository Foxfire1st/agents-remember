"""Focused unit tests for L93-R1..L93-R4 (<= 4 collected unit cases using unittest subTest)."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from unittest import mock

from agents_remember.application import tool_response
from agents_remember.application.knowledge_integrity_answer import integrity_answer
from agents_remember.errors import ContractSidecarError
from agents_remember.kernel.coordination_context.contract_sidecars import (
    CONTRACT_SIDECARS_DIR,
    PARTIAL_LANDINGS_FILENAME,
    PARTIAL_LANDINGS_SCHEMA,
    POST_LANDING_DEBT_FILENAME,
    POST_LANDING_DEBT_SCHEMA,
    PRE_PR_ATTESTATION_FILENAME,
    PRE_PR_ATTESTATION_SCHEMA,
    legacy_sidecar_path,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.memory_quality.knowledge_validator.registry import (
    merge_reported_rule_ids,
    writer_reported_rule_ids,
)
from agents_remember.memory_quality.knowledge_validator.rules_history import OPEN_CROSSING_RULE
from agents_remember.memory_quality.knowledge_validator.trees import CodePathSet, KnowledgeTree
from agents_remember.memory_quality.knowledge_validator.validator import validate_tree
from agents_remember.models.knowledge_files.canonical import canonical_text
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
from agents_remember.models.knowledge_files.history import is_open_history
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.models.task_retirement import MasterRetirementProof, PostLandingDebt
from agents_remember.tasks.document_field_effects import (
    AUDIT,
    TASK_DOCUMENT_FIELD_EFFECTS,
)
from agents_remember.worktrees.integration.landing_debt.format import (
    bound_unstructured_refusal,
    format_landing_refusal,
    rule_totals_dict,
    stale_entries_answer,
)
from agents_remember.worktrees.integration.landing_debt.sidecar import (
    DEFAULT_REPAIR_ROUTE,
    MAX_PARTIAL_LANDING_ACKS,
    DebtCaptureSpec,
    clear_post_landing_debt,
    debt_sidecar_path,
    is_partial_landing_acknowledged,
    matching_post_landing_debt,
    partial_landings_path,
    pre_pr_attestation_path,
    record_partial_landing,
    stage_post_landing_debt,
    verify_pre_pr_attestation,
)
from agents_remember.worktrees.services import (
    DEPENDENTS_STALE_CODE,
    STALE_AT_LANDING_CODE,
    UNVERIFIABLE_AT_LANDING_CODE,
    LandingGateFinding,
    LandingGateVerdict,
    StaleDocumentsDebt,
    StaleEntryDebt,
)
from agents_remember.worktrees.worktree_contract import WorktreeContract

_LAYOUT = canonical_text({"schema": "ar-memory-layout/v2", "conversion": "1"}).encode("utf-8")
_CROSSING_PATH = "knowledge/history/261130-FEA-crossing-1.json"
_OTHER_CROSSING_PATH = "knowledge/history/261213-OTHER-crossing-1.json"


def _crossing_bytes(
    crossing_id: str,
    *,
    closed: bool,
    shared_revisions: list[dict[str, object]] | None = None,
) -> bytes:
    doc: dict[str, object] = {
        "schema": "ar-history/v1",
        "crossing": crossing_id,
        "closed": closed,
        "rows": [],
    }
    if shared_revisions is not None:
        doc["sharedRevisions"] = shared_revisions
    return canonical_text(doc).encode("utf-8")


def _tree(label: str, extra: dict[str, bytes]) -> KnowledgeTree:
    return KnowledgeTree(label=label, files={LAYOUT_MARKER_PATH: _LAYOUT, **extra})


def _complete_answer(tool: str, whole: dict[str, object], locator: str) -> dict[str, object]:
    directory = Path(locator).parent
    recorded = tool_response._LoggedAnswer(locator, None, 0, directory)
    config = McpRuntimeConfig(
        config_path=directory / "settings.json",
        coordination_root=directory,
        workspace_root=directory,
        transcript_root=directory / "logs" / "mcp",
    )
    with (
        mock.patch.object(tool_response, "_record_answer_log", return_value=recorded),
        mock.patch.object(tool_response, "_append_answer_line", return_value=None),
    ):
        return tool_response.complete_tool_response(tool, whole, config=config)


def _make_r3_findings() -> tuple[list[LandingGateFinding], StaleDocumentsDebt]:
    stale_findings = [
        LandingGateFinding(
            STALE_AT_LANDING_CODE,
            f"pkg/file_{i:02d}.py",
            f"RLZ-{i:06d} of INV-AAAAAA is stale at {'a' * 40}; " + "detail " * 35,
        )
        for i in range(31)
    ]
    history_finding = LandingGateFinding(
        "knowledge-history-not-closed",
        _CROSSING_PATH,
        "the crossing history file is not closed",
    )
    docs_finding = LandingGateFinding(
        DEPENDENTS_STALE_CODE,
        "dependents",
        "Made stale since the base: " + ", ".join(f"docs/d{i}.md" for i in range(9)),
    )
    stale_docs = StaleDocumentsDebt(
        count=9,
        documents=tuple(f"docs/d{i}.md" for i in range(9)),
        refused_since_base=tuple(f"docs/d{i}.md" for i in range(9)),
    )
    return [*stale_findings, history_finding, docs_finding], stale_docs


def _sample_series_contract(root: Path) -> WorktreeContract:
    return WorktreeContract(
        task_id="MASTER",
        task_name="master",
        repo_name="repo",
        workflow_kind="light-task",
        memory_mode="external",
        coordination_root=root / "coord",
        task_root=root / "coord" / "tasks" / "repo" / "master",
        contract_path=root / "coord" / "tasks" / "repo" / "master" / "series-contract.md",
        task_artifact=root / "coord" / "tasks" / "repo" / "master" / "task.md",
        worktree_group=root / "coord" / "worktrees" / "repo" / "master-ar",
        code_repo_path=root / "code",
        code_source_branch="main",
        code_work_branch="ar/master",
        code_base_commit="1" * 40,
        code_worktree=root / "wt-code",
        memory_repo_path=root / "memory",
        memory_source_branch="main",
        memory_work_branch="ar/master",
        memory_base_commit="2" * 40,
        memory_worktree=root / "wt-memory",
        ledger_path=root / "wt-memory" / "memory.md",
        kind="series",
    )


class LandingDebtAndCrossingUnitTests(unittest.TestCase):
    """Four subTest-grouped unit cases covering R1, R2, R3, and R4 pure contracts."""

    def test_r1_unclosed_crossing_validator_rule(self) -> None:
        code = CodePathSet(label="code", paths=frozenset())
        open_real = _crossing_bytes("261130-FEA-crossing-1", closed=False)
        open_other = _crossing_bytes("261213-OTHER-crossing-1", closed=False)
        closed_with_shared = _crossing_bytes(
            "261130-FEA-crossing-1",
            closed=True,
            shared_revisions=[{"record": "INV-AAAAAA", "revision": 2}],
        )

        with self.subTest("rule registration metadata"):
            self.assertIn(OPEN_CROSSING_RULE.id, writer_reported_rule_ids())
            self.assertNotIn(OPEN_CROSSING_RULE.id, merge_reported_rule_ids())

        with self.subTest("no-base audit refuses real open crossing fixture on Day 0"):
            report = validate_tree(_tree("cand", {_CROSSING_PATH: open_real}), code=code)
            rules = [v.rule for v in report.refusals]
            self.assertIn("R93-crossing-closed", rules)
            matching = [v for v in report.refusals if v.rule == "R93-crossing-closed"]
            self.assertIn("worktree_sync(resolution_action='continue')", matching[0].message)

        with self.subTest("closed crossing with empty rows and sharedRevisions passes"):
            report = validate_tree(_tree("cand", {_CROSSING_PATH: closed_with_shared}), code=code)
            self.assertNotIn("R93-crossing-closed", [v.rule for v in report.violations])

        with self.subTest("only bases[0] exempts byte-identical open crossing; bases[1] refuses"):
            base0 = _tree("base0", {_CROSSING_PATH: open_real})
            empty_base = _tree("base0-clean", {})
            incoming = _tree("incoming", {_CROSSING_PATH: open_real})
            cand = _tree("cand", {_CROSSING_PATH: open_real})

            ok_report = validate_tree(cand, bases=[base0], code=code)
            self.assertNotIn("R93-crossing-closed", [v.rule for v in ok_report.refusals])
            self.assertEqual(ok_report.inherited_open_history, (_CROSSING_PATH,))

            # Incoming bases[1] MUST NOT exempt an open crossing on fast-forward or 2-parent merge.
            refused_ff = validate_tree(cand, bases=[empty_base, incoming], code=code)
            self.assertIn("R93-crossing-closed", [v.rule for v in refused_ff.refusals])

            # Modified open crossing vs bases[0] is refused.
            modified_cand = _tree(
                "mod",
                {
                    _CROSSING_PATH: _crossing_bytes(
                        "261130-FEA-crossing-1",
                        closed=False,
                        shared_revisions=[{"record": "INV-AAAAAA", "revision": 2}],
                    )
                },
            )
            refused_mod = validate_tree(modified_cand, bases=[base0], code=code)
            self.assertIn("R93-crossing-closed", [v.rule for v in refused_mod.refusals])

        with self.subTest("exempt_open_crossing exempts only the single journal-owned path"):
            both = _tree("parked", {_CROSSING_PATH: open_real, _OTHER_CROSSING_PATH: open_other})
            report = validate_tree(both, code=code, exempt_open_crossing=_CROSSING_PATH)
            refused_paths = [v.path for v in report.refusals if v.rule == "R93-crossing-closed"]
            self.assertEqual(refused_paths, [_OTHER_CROSSING_PATH])

        with self.subTest("conversion mode skips R93-crossing-closed"):
            report = validate_tree(_tree("conv", {_CROSSING_PATH: open_real}), conversion=True)
            self.assertNotIn("R93-crossing-closed", [v.rule for v in report.violations])

        with self.subTest("is_open_history rejects corrupt/non-history JSON and Mapping survives"):
            self.assertTrue(is_open_history(open_real))
            self.assertFalse(is_open_history(b"{corrupt json"))
            self.assertFalse(is_open_history(b'{"schema": "other/v1", "closed": false}'))

            class _ReadOnlyMapping(Mapping[str, object]):
                def __init__(self, data: dict[str, object]) -> None:
                    self._data = data

                def __getitem__(self, key: str) -> object:
                    return self._data[key]

                def __iter__(self) -> Iterator[str]:
                    return iter(self._data)

                def __len__(self) -> int:
                    return len(self._data)

            with mock.patch(
                "agents_remember.application.knowledge_integrity_answer._inherited_open_history",
                return_value=[_CROSSING_PATH],
            ):
                projected = integrity_answer(
                    _ReadOnlyMapping(
                        {"state": "reported", "memoryRoot": "/tmp/m", "bases": ["1" * 40]}
                    )
                )
            self.assertEqual(projected.get("inheritedOpenHistory"), [_CROSSING_PATH])

    def _assert_seven_code_and_unstructured_bounding(self) -> None:
        seven = [
            LandingGateFinding(
                f"knowledge-rule-code-{i:02d}",
                f"mcp/src/agents_remember/deep/nested/module_{i:02d}/service_handler.py",
                f"distinct blocker detail number {i} explaining violation",
            )
            for i in range(7)
        ]
        rendered_seven = format_landing_refusal("b" * 40, seven)
        for i in range(7):
            self.assertIn(f"[knowledge-rule-code-{i:02d}]", rendered_seven)
        bounded_raw, was_cut = bound_unstructured_refusal(
            "header line\n" + "\n".join(f"- violation line {i}" for i in range(200))
        )
        self.assertTrue(was_cut)
        self.assertIn("more line(s) (full refusal in log)", bounded_raw)
        single_line_raw = "validator refused: " + ("x" * 9000)
        bounded_single, single_cut = bound_unstructured_refusal(single_line_raw)
        self.assertTrue(single_cut)
        self.assertIn("... (full refusal in log)", bounded_single)
        whole_single: dict[str, object] = {
            "ok": False,
            "state": "refused",
            "code": "knowledge-gate-refused",
            "summary": bounded_single,
            "detail": bounded_single,
            "fullDetail": single_line_raw,
        }
        ans_single = _complete_answer(
            "worktree_record_landing", whole_single, "/coordination/logs/mcp/single.json"
        )
        self.assertEqual(ans_single["code"], "knowledge-gate-refused")
        self.assertIn("... (full refusal in log)", str(ans_single.get("detail", "")))

    def test_r3_rule_grouped_refusal_format_and_overflow_delivery(self) -> None:
        all_findings, stale_docs = _make_r3_findings()

        with self.subTest("31+1+1 refusal groups rare blockers first and avoids silent truncation"):
            rendered = format_landing_refusal("b" * 40, all_findings, stale_documents=stale_docs)
            self.assertLessEqual(len(rendered), 8192)
            lines = rendered.splitlines()
            header = lines[0]
            self.assertIn("33 finding(s):", header)
            self.assertIn("1 knowledge-history-not-closed", header)
            self.assertIn("1 knowledge-dependents-stale-at-master-end (9 documents)", header)
            self.assertIn("31 knowledge-stale-at-landing", header)
            idx_hist = rendered.index("[knowledge-history-not-closed]")
            idx_dep = rendered.index("[knowledge-dependents-stale-at-master-end]")
            idx_stale = rendered.index("[knowledge-stale-at-landing]")
            self.assertLess(idx_hist, idx_stale)
            self.assertLess(idx_dep, idx_stale)
            self.assertIn("more [knowledge-stale-at-landing] (full findings in log)", rendered)

        with self.subTest("projected and overflow-cut refusal retains rule totals and log handle"):
            rendered = format_landing_refusal("b" * 40, all_findings, stale_documents=stale_docs)
            totals = rule_totals_dict(all_findings, stale_docs)
            whole: dict[str, object] = {
                "ok": False,
                "state": "refused",
                "code": "knowledge-gate-refused",
                "summary": rendered.splitlines()[0],
                "detail": rendered,
                "findings": [f.to_dict() for f in all_findings],
                "ruleTotals": totals,
            }
            locator = "/coordination/logs/mcp/detail.json"
            answer = _complete_answer("worktree_record_landing", whole, locator)
            self.assertEqual(answer["ok"], False)
            self.assertEqual(answer["code"], "knowledge-gate-refused")
            self.assertEqual(answer["ruleTotals"], totals)
            self.assertEqual(answer["log"], locator)
            self.assertIn("33 finding(s):", str(answer["summary"]))

        with self.subTest(
            "overflow-cut debt answer retains both staleEntries and staleDocuments count"
        ):
            entries = [
                StaleEntryDebt(
                    f"pkg/file_{i:02d}.py",
                    f"RLZ-{i:06d}",
                    "INV-AAAAAA",
                    "long message " * 80,
                )
                for i in range(4)
            ]
            whole_debt: dict[str, object] = {
                "ok": True,
                "state": "recorded",
                "nextStep": {
                    "summary": "Finalize task edge.",
                    "nextTool": "lifecycle_finalize_task",
                },
                "staleEntries": stale_entries_answer(entries),
                "staleDocuments": {"count": 9, "documents": [f"docs/d{i}.md" for i in range(9)]},
            }
            answer = _complete_answer(
                "worktree_record_landing", whole_debt, "/coordination/logs/mcp/debt.json"
            )
            self.assertTrue(answer.get("overflow"))
            self.assertEqual(answer["staleEntries"]["count"], 4)  # type: ignore[index]
            self.assertEqual(answer["staleDocuments"]["count"], 9)  # type: ignore[index]

        with self.subTest("7 distinct codes keep every [code] tag intact and bound unstructured"):
            self._assert_seven_code_and_unstructured_bounding()

        with self.subTest("checkpointed overflow answer keeps declared short fields"):
            whole_cp: dict[str, object] = {
                "ok": True,
                "state": "checkpointed",
                "summary": "word " * 800,
                "nextStep": {"summary": "Continue standing master.", "nextTool": "worktree_sync"},
            }
            ans_cp = _complete_answer(
                "worktree_record_landing", whole_cp, "/coordination/logs/mcp/cp.json"
            )
            self.assertTrue(ans_cp.get("overflow"))
            self.assertEqual(ans_cp.get("state"), "checkpointed")

    def test_r4_typed_verdict_debt_classification_and_proof_schema(self) -> None:
        stale_f = LandingGateFinding(STALE_AT_LANDING_CODE, "a.py", "stale")
        dep_f = LandingGateFinding(DEPENDENTS_STALE_CODE, "dependents", "docs stale")

        with self.subTest("hard-refuse codes never classify as debt-only"):
            for bad_code in (
                "knowledge-history-not-closed",
                "knowledge-history-unowned",
                "knowledge-history-not-identical",
                "knowledge-worklist-incomplete",
                UNVERIFIABLE_AT_LANDING_CODE,
                "unknown-custom-code",
            ):
                verdict = LandingGateVerdict(
                    findings=(stale_f, LandingGateFinding(bad_code, "p", "msg"))
                )
                self.assertFalse(verdict.is_debt_only, bad_code)

        with self.subTest("unverifiable or uncomputable documents block debt-only"):
            self.assertFalse(
                LandingGateVerdict(
                    findings=(dep_f,),
                    stale_documents=StaleDocumentsDebt(
                        count=1, documents=("d.md",), unverifiable=("d.md",)
                    ),
                ).is_debt_only
            )
            self.assertFalse(
                LandingGateVerdict(
                    findings=(dep_f,),
                    stale_documents=StaleDocumentsDebt(count=0, documents=(), uncomputable="boom"),
                ).is_debt_only
            )

        with self.subTest(
            "MasterRetirementProof preserves debt-free byte-identity and carries debt"
        ):
            ref = TaskDocumentRef(repository="agents-remember", path="master/task.json")
            arch = TaskDocumentRef(repository="agents-remember", path="0_archive/master/task.json")
            base_proof = MasterRetirementProof(
                masterRef=ref,
                archiveRef=arch,
                reason="done",
                retiredAt="2026-12-13T00:00:00+00:00",
                removedOrchestrates=[],
                removedGraphNodes=0,
                removedEdges=[],
                affirmedEdges=[],
                masterJsonSha256="a" * 64,
                masterMarkdownSha256="b" * 64,
                readinessFacts=[],
            )
            dumped_clean = json.loads(base_proof.model_dump_json(exclude={"postLandingDebt"}))
            self.assertNotIn("postLandingDebt", dumped_clean)

            debt = PostLandingDebt(
                codeCommit="c" * 40,
                memoryContentCommit="d" * 40,
                codeBase="e" * 40,
                memoryBase="f" * 40,
                prePrGate="bypassed",
                staleEntries=["a.py#RLZ-1"],
                staleEntryCount=1,
                staleDocuments=["docs/guide.md"],
                staleDocumentCount=1,
                refusedSinceBase=["docs/guide.md"],
                refusedByOwnLeaf={"docs/other.md": ["L1"]},
                repairRoute=DEFAULT_REPAIR_ROUTE,
            )
            with_debt = base_proof.model_copy(update={"postLandingDebt": debt})
            self.assertEqual(with_debt.postLandingDebt, debt)
            self.assertEqual(
                TASK_DOCUMENT_FIELD_EFFECTS[MasterRetirementProof]["postLandingDebt"],
                AUDIT,
            )
            for field_name in PostLandingDebt.model_fields:
                self.assertEqual(
                    TASK_DOCUMENT_FIELD_EFFECTS[PostLandingDebt][field_name],
                    AUDIT,
                )

    def test_r4_sidecar_staging_and_partial_landing_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            contract = _sample_series_contract(root)
            with self.subTest("stage_post_landing_debt keys to exact commit pair"):
                entry = StaleEntryDebt("a.py", "RLZ-1", "INV-1", "stale")
                docs = StaleDocumentsDebt(
                    count=1,
                    documents=("docs/a.md",),
                    refused_since_base=("docs/a.md",),
                    answer={"count": 1, "documents": ["docs/a.md"]},
                )
                path, _ = stage_post_landing_debt(
                    contract,
                    DebtCaptureSpec(
                        code_commit="3" * 40,
                        memory_commit="4" * 40,
                        code_base="1" * 40,
                        memory_base="2" * 40,
                        stale_entries=(entry,),
                        stale_documents=docs,
                        pre_pr_gate="bypassed",
                    ),
                )
                self.assertTrue(path.is_file())
                matched = matching_post_landing_debt(
                    contract, code_commit="3" * 40, memory_commit="4" * 40
                )
                self.assertIsNotNone(matched)
                assert matched is not None
                self.assertEqual(matched["codeBase"], "1" * 40)
                self.assertEqual(matched["memoryBase"], "2" * 40)
                self.assertIsNone(
                    matching_post_landing_debt(
                        contract, code_commit="9" * 40, memory_commit="4" * 40
                    )
                )

            with self.subTest("partial landings store tracks repeated partial releases"):
                record_partial_landing(
                    contract,
                    code_commit="a" * 40,
                    memory_commit="b" * 40,
                    code_tip="a" * 40,
                    memory_tip="b" * 40,
                )
                record_partial_landing(
                    contract,
                    code_commit="c" * 40,
                    memory_commit="d" * 40,
                    code_tip="c" * 40,
                    memory_tip="d" * 40,
                )
                self.assertTrue(
                    is_partial_landing_acknowledged(
                        contract, code_tip="a" * 40, memory_tip="b" * 40
                    )
                )
                self.assertTrue(
                    is_partial_landing_acknowledged(
                        contract, code_tip="c" * 40, memory_tip="d" * 40
                    )
                )
                self.assertFalse(
                    is_partial_landing_acknowledged(
                        contract, code_tip="e" * 40, memory_tip="f" * 40
                    )
                )

            with self.subTest("partial landings store caps retained acknowledgements"):
                for idx in range(MAX_PARTIAL_LANDING_ACKS + 8):
                    h = f"{idx:040x}"
                    record_partial_landing(
                        contract,
                        code_commit=h,
                        memory_commit=h,
                        code_tip=h,
                        memory_tip=h,
                    )
                stored = json.loads(partial_landings_path(contract).read_text(encoding="utf-8"))
                self.assertLessEqual(len(stored["acknowledgements"]), MAX_PARTIAL_LANDING_ACKS)
                self.assertEqual(partial_landings_path(contract).parent.name, CONTRACT_SIDECARS_DIR)

            self._assert_partial_landings_legacy_seeding(contract)
            self._assert_clear_post_landing_debt_legacy_first(contract)
            self._assert_pre_pr_attestation_lstat_refusals(root, contract)

    def _assert_partial_landings_legacy_seeding(self, contract: WorktreeContract) -> None:
        with self.subTest("partial landings seeds from legacy ONLY on genuine canonical ENOENT"):
            canonical_pl = partial_landings_path(contract)
            legacy_pl = legacy_sidecar_path(contract.contract_path, PARTIAL_LANDINGS_FILENAME)
            canonical_pl.unlink()
            legacy_pl.write_text(
                json.dumps(
                    {
                        "schema": PARTIAL_LANDINGS_SCHEMA,
                        "acknowledgements": [
                            {
                                "codeCommit": "1" * 40,
                                "memoryContentCommit": "2" * 40,
                                "codeTip": "1" * 40,
                                "memoryTip": "2" * 40,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            record_partial_landing(
                contract,
                code_commit="3" * 40,
                memory_commit="4" * 40,
                code_tip="3" * 40,
                memory_tip="4" * 40,
            )
            self.assertTrue(canonical_pl.is_file())
            self.assertFalse(legacy_pl.exists())
            self.assertTrue(
                is_partial_landing_acknowledged(contract, code_tip="1" * 40, memory_tip="2" * 40)
            )
            self.assertTrue(
                is_partial_landing_acknowledged(contract, code_tip="3" * 40, memory_tip="4" * 40)
            )
            legacy_pl.write_text(
                json.dumps(
                    {
                        "schema": PARTIAL_LANDINGS_SCHEMA,
                        "acknowledgements": [
                            {
                                "codeCommit": "7" * 40,
                                "memoryContentCommit": "8" * 40,
                                "codeTip": "7" * 40,
                                "memoryTip": "8" * 40,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            record_partial_landing(
                contract,
                code_commit="5" * 40,
                memory_commit="6" * 40,
                code_tip="5" * 40,
                memory_tip="6" * 40,
            )
            self.assertFalse(legacy_pl.exists())
            self.assertFalse(
                is_partial_landing_acknowledged(contract, code_tip="7" * 40, memory_tip="8" * 40)
            )

    def _assert_clear_post_landing_debt_legacy_first(self, contract: WorktreeContract) -> None:
        with self.subTest("clear_post_landing_debt removes legacy copies BEFORE canonical"):
            canonical_debt = debt_sidecar_path(contract)
            legacy_debt = legacy_sidecar_path(contract.contract_path, POST_LANDING_DEBT_FILENAME)
            wt_debt = contract.worktree_group / POST_LANDING_DEBT_FILENAME
            wt_debt.parent.mkdir(parents=True, exist_ok=True)
            debt_payload = json.dumps(
                {
                    "schema": POST_LANDING_DEBT_SCHEMA,
                    "codeCommit": "3" * 40,
                    "memoryContentCommit": "4" * 40,
                }
            )
            canonical_debt.parent.mkdir(parents=True, exist_ok=True)
            canonical_debt.write_text(debt_payload, encoding="utf-8")
            legacy_debt.write_text(debt_payload, encoding="utf-8")
            wt_debt.write_text(debt_payload, encoding="utf-8")

            unlink_order: list[Path] = []
            real_unlink = Path.unlink

            def _tracking_unlink(target: Path, *args: object, **kwargs: object) -> None:
                unlink_order.append(target)
                if target == canonical_debt:
                    raise OSError("simulated crash before canonical unlink")
                real_unlink(target, *args, **kwargs)  # type: ignore[arg-type]

            with (
                mock.patch.object(Path, "unlink", autospec=True, side_effect=_tracking_unlink),
                self.assertRaises(ContractSidecarError),
            ):
                clear_post_landing_debt(contract)
            self.assertEqual(unlink_order, [legacy_debt, wt_debt, canonical_debt])
            self.assertFalse(legacy_debt.exists())
            self.assertFalse(wt_debt.exists())
            self.assertTrue(canonical_debt.is_file())
            clear_post_landing_debt(contract)
            self.assertFalse(canonical_debt.exists())

    def _assert_pre_pr_attestation_lstat_refusals(
        self, root: Path, contract: WorktreeContract
    ) -> None:
        with self.subTest("pre-pr-attestation refuses ENOTDIR, malformed, and symlinks"):
            attest_canon = pre_pr_attestation_path(contract)
            attest_legacy = legacy_sidecar_path(contract.contract_path, PRE_PR_ATTESTATION_FILENAME)
            valid_attest = json.dumps(
                {
                    "schema": PRE_PR_ATTESTATION_SCHEMA,
                    "verdict": "pass",
                    "codeHead": "1" * 40,
                    "memoryHead": "2" * 40,
                }
            )
            attest_canon.parent.mkdir(parents=True, exist_ok=True)
            attest_canon.write_text("{bad", encoding="utf-8")
            attest_legacy.write_text(valid_attest, encoding="utf-8")
            with self.assertRaises(ContractSidecarError):
                verify_pre_pr_attestation(contract, code_commit="1" * 40, memory_commit="2" * 40)
            attest_canon.unlink()

            target_attest = root / "target-attest.json"
            target_attest.write_text(valid_attest, encoding="utf-8")
            attest_canon.symlink_to(target_attest)
            with self.assertRaises(ContractSidecarError):
                verify_pre_pr_attestation(contract, code_commit="1" * 40, memory_commit="2" * 40)
            attest_canon.unlink()

            for child in list(attest_canon.parent.iterdir()):
                child.unlink()
            attest_canon.parent.rmdir()
            attest_canon.parent.write_text("file", encoding="utf-8")
            with self.assertRaises(ContractSidecarError):
                verify_pre_pr_attestation(contract, code_commit="1" * 40, memory_commit="2" * 40)
            attest_canon.parent.unlink()

            real_sc = root / "real-sc"
            real_sc.mkdir(exist_ok=True)
            attest_canon.parent.symlink_to(real_sc)
            with self.assertRaises(ContractSidecarError):
                verify_pre_pr_attestation(contract, code_commit="1" * 40, memory_commit="2" * 40)
            attest_canon.parent.unlink()

            attest_legacy.unlink()
            attest_legacy.symlink_to(target_attest)
            with self.assertRaises(ContractSidecarError):
                verify_pre_pr_attestation(contract, code_commit="1" * 40, memory_commit="2" * 40)
            attest_legacy.unlink()

            sym_dir = root / "sym-contract-dir"
            sym_dir.symlink_to(contract.contract_path.parent)
            sym_contract = replace(contract, contract_path=sym_dir / "series-contract.md")
            with self.assertRaises(ContractSidecarError):
                verify_pre_pr_attestation(
                    sym_contract, code_commit="1" * 40, memory_commit="2" * 40
                )
            sym_dir.unlink()

            reports_dir = contract.worktree_group / "reports"
            reports_dir.parent.mkdir(parents=True, exist_ok=True)
            real_reports = root / "real-reports"
            real_reports.mkdir(exist_ok=True)
            reports_dir.symlink_to(real_reports)
            with self.assertRaises(ContractSidecarError):
                verify_pre_pr_attestation(contract, code_commit="1" * 40, memory_commit="2" * 40)
            reports_dir.unlink()
