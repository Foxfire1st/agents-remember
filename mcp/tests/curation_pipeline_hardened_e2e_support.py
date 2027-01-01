"""Shared isolated Git+memory world builders and prompt helpers for hardened E2E tests."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import curation_pipeline_repair_fixtures as fx
import curator_reviewer_replay_support as rrs
from agents_remember.application.curation_pipeline.config import PipelineConfig
from agents_remember.application.curation_pipeline.post_mqc_checkpoint import capture_live_tree
from agents_remember.application.knowledge_worklist.code import CodeTrees
from agents_remember.application.knowledge_write_route import WriteSubmission, leaf_write_report
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.curation_pipeline import LLMCallRequest, RepairDirective
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks.route_review import ReviewFinding
from agents_remember.worktrees.worktree_contract import WorktreeContract, write_contract

LEAF_ID = "261210-DM-L1"
ORIG = {"task": "261210-DM", "leaf": "261210-DM-L0"}


@dataclass(frozen=True, slots=True)
class HardenedWorld:
    root: Path
    config: McpRuntimeConfig
    task_ref: TaskDocumentRef
    contract: WorktreeContract
    task_dir: Path
    code_base: str
    mem_base: str

    @property
    def code_wt(self) -> Path:
        return self.contract.code_worktree

    @property
    def mem_wt(self) -> Path:
        assert self.contract.memory_worktree is not None
        return self.contract.memory_worktree


class FpReplayBackend(rrs._RoutingReplayBackend):
    def __init__(
        self, handler: Callable[[LLMCallRequest, int], dict[str, Any]], fp: Mapping[str, Any]
    ) -> None:
        super().__init__(handler)
        self._fp = dict(fp)

    def profile_fingerprint(self) -> dict[str, Any]:
        return dict(self._fp)


def anc(repo: Path, base: str, rel: str, loc: dict[str, Any]) -> dict[str, Any]:
    tree = fx.git_cmd(repo, "rev-parse", f"{base}^{{tree}}")
    trees = CodeTrees.open(repo, tree, tree)
    blob = trees.base()[rel]
    res = trees.resolve(rel, loc, blob, blob)
    assert res is not None and res.content is not None, (rel, loc, res)
    return {"locator": loc, "blob": blob, "content": res.content}


def rlz(
    rid: str, iid: str, anchor: dict[str, Any], role: str = "primary-authority"
) -> dict[str, Any]:
    return {
        "id": rid,
        "invariant": iid,
        "role": role,
        "rationale": f"Realizes {iid}.",
        "anchor": anchor,
    }


def cards(rel: str, text: str, realizes: Sequence[dict[str, Any]] = ()) -> dict[str, str]:
    sc = {
        "schema": "ar-onboarding-file/v1",
        "path": rel,
        "references": {},
        "realizes": list(realizes),
    }
    return {
        f"onboarding/{rel}.md": f"# {Path(rel).name}\n\n## Purpose\n\n{text}\n",
        f"onboarding/{rel}.json": canonical_text(sc),
    }


def inv_doc(iid: str, stmt: str) -> str:
    return canonical_text(
        {
            "schema": "ar-invariant/v1",
            "id": iid,
            "revision": 1,
            "status": "accepted",
            "statement": stmt,
            "applicability": "Always.",
            "conditions": [],
            "exclusions": [],
            "supersedes": [],
            "admission": "legacy-unassessed",
            "origin": ORIG,
        }
    )


def fam_doc(fid: str, title: str, guar: str, members: Sequence[str], routes: Sequence[str]) -> str:
    return canonical_text(
        {
            "schema": "ar-family/v1",
            "id": fid,
            "revision": 1,
            "status": "accepted",
            "title": title,
            "guarantee": guar,
            "members": list(members),
            "routes": list(routes),
            "admission": "legacy-unassessed",
            "origin": ORIG,
        }
    )


def dep_doc(
    did: str,
    doc: str,
    stands_on: list[dict[str, Any]],
    cb: str,
    dfrs: Sequence[dict[str, Any]] = (),
) -> str:
    out: dict[str, Any] = {
        "schema": "ar-dependent/v1",
        "id": did,
        "revision": 1,
        "document": doc,
        "stands_on": stands_on,
        "confirmed": {"task": "261210-DM-L0", "role": "curator", "commit": cb, "statement": doc},
        "origin": ORIG,
    }
    if dfrs:
        out["deferrals"] = list(dfrs)
    return canonical_text(out)


def hrow(subj: str, disp: str, reason: str, **kw: Any) -> dict[str, Any]:
    return {"subject": subj, "disposition": disp, "reason": reason, **kw}


def _write_map(root: Path, files: Mapping[str, str | bytes]) -> None:
    for rel, content in files.items():
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            dst.write_bytes(content)
        else:
            dst.write_text(content, encoding="utf-8")


def seed_world(
    root: Path,
    code_files: Mapping[str, str | bytes],
    mem_builder: Callable[[Path, str], Mapping[str, str | bytes]],
) -> HardenedWorld:
    cfg, task_ref, contract, task_dir = fx.build_leaf_world(root, max_rounds=3)
    assert contract.memory_worktree is not None and contract.memory_repo_path is not None
    cr, mr = contract.code_repo_path, contract.memory_repo_path
    if (cr / "src/app.py").exists():
        fx.git_cmd(cr, "rm", "-q", "src/app.py")
    _write_map(cr, code_files)
    fx.git_cmd(cr, "add", "-A")
    fx.git_cmd(cr, "commit", "-qm", "seed code")
    cb = fx.git_cmd(cr, "rev-parse", "HEAD")
    fx.git_cmd(cr, "update-ref", "refs/remotes/origin/main", cb)
    fx.git_cmd(contract.code_worktree, "reset", "--hard", "-q", cb)
    fx.git_cmd(contract.code_worktree, "clean", "-fd", "-q")

    base_mem: dict[str, str | bytes] = {
        ".gitignore": "briefs/\nonboarding/**/overview.index.json\n.agents-remember/\n",
        "knowledge/layout.json": canonical_text(
            {"schema": "ar-memory-layout/v2", "conversion": "1"}
        ),
        "INDEX.md": "# Index\n",
    }
    base_mem.update(mem_builder(cr, cb))
    _write_map(mr, base_mem)
    fx.git_cmd(mr, "add", "-A")
    fx.git_cmd(mr, "commit", "-qm", f"seed memory\n\nCode-Commit: {cb}")
    mb = fx.git_cmd(mr, "rev-parse", "HEAD")
    fx.git_cmd(mr, "update-ref", "refs/remotes/origin/main", mb)
    fx.git_cmd(contract.memory_worktree, "reset", "--hard", "-q", mb)
    fx.git_cmd(contract.memory_worktree, "clean", "-fd", "-q")

    ct = replace(contract, code_base_commit=cb, memory_base_commit=mb)
    write_contract(ct.contract_path, ct)
    rrs._seed_topology_docs(ct, cfg.coordination_root)
    return HardenedWorld(root, cfg, task_ref, ct, task_dir, cb, mb)


def make_cfg(
    w: HardenedWorld, name: str = "out", *, req_id: str | None = None, agent_id: str = "cur-e2e"
) -> PipelineConfig:
    return fx.make_leaf_cfg(
        w.contract,
        w.config.config_path,
        w.config.coordination_root,
        w.root / name,
        receipt_request_id=req_id or str(uuid.uuid4()),
        receipt_agent_id=agent_id,
    )


def pjson(prompt: str, marker: str, end: str = "") -> Any:
    body = prompt.split(marker, 1)[1]
    raw = (body.split(end, 1)[0] if end else body).lstrip()
    return json.JSONDecoder().raw_decode(raw)[0]


def pinputs(prompt: str) -> list[dict[str, Any]]:
    raw = pjson(prompt, "--- INPUTS ---\n")
    if isinstance(raw, dict) and isinstance(raw.get("items"), list):
        return list(raw["items"])
    return list(raw)


def s1_reply(prompt: str) -> dict[str, Any]:
    out: list[dict[str, Any]] = []
    for c in pjson(prompt, "--- CARDS ---\n", "\nExpected cards:"):
        cid, alw = str(c["card"]), list(c.get("allowed_actions") or ())
        if not c.get("exists") and "create" in alw:
            ed = [{"heading": "## Purpose", "operation": "insert", "body": f"Covers {cid}."}]
            out.append(
                {
                    "id": cid,
                    "card": cid,
                    "action": "create",
                    "summary": f"Create {cid}.",
                    "behavior_changed": True,
                    "section_edits": ed,
                }
            )
        elif "update" in alw:
            ed = [{"heading": "## Purpose", "operation": "replace", "body": f"Updated {cid}."}]
            out.append(
                {
                    "id": cid,
                    "card": cid,
                    "action": "update",
                    "summary": f"Update {cid}.",
                    "behavior_changed": True,
                    "section_edits": ed,
                }
            )
        else:
            out.append(
                {
                    "id": cid,
                    "card": cid,
                    "action": "unchanged",
                    "summary": f"Same {cid}.",
                    "behavior_changed": False,
                }
            )
    return {"items": out}


def no_inv(prompt: str) -> dict[str, Any]:
    return {
        "items": [
            {
                "id": it["id"],
                "decision": "no_invariant",
                "reason": "Helper.",
                "entries": [],
                "records": [],
                "history_rows": [],
            }
            for it in pinputs(prompt)
        ]
    }


def forbid_llm(req: LLMCallRequest, _i: int) -> dict[str, Any]:
    raise AssertionError(f"Expected 0 LLM calls, got {req.phase}")


def rec_json(path: Path, cfg: PipelineConfig) -> Path:
    return fx.write_json(
        path,
        {
            "schema": "ar-role-execution/v1",
            "requestId": cfg.receipt_request_id,
            "agentId": cfg.receipt_agent_id,
            "innerSeats": [],
        },
    )


def _s2_mem_files(cr: Path, cb: str) -> dict[str, str]:
    def _lr(start: int, end: int) -> dict[str, Any]:
        return {"kind": "line_range", "start": start, "end": end}

    m: dict[str, str] = {"onboarding/overview.md": "# Root\n\n## Purpose\n\nRoot.\n"}
    m |= cards(
        "pkg/gate.py",
        "Gate.",
        [
            rlz(
                "RLZ-A00001",
                "INV-AAAAAA",
                anc(cr, cb, "pkg/gate.py", {"kind": "symbol", "name": "gate"}),
            )
        ],
    )
    m |= cards(
        "src/RoleLaunchFeatures.tsx",
        "Launch.",
        [rlz("RLZ-000KJN", "INV-002A1G", anc(cr, cb, "src/RoleLaunchFeatures.tsx", _lr(1, 3)))],
    )
    m |= cards(
        "src/OtherA.tsx",
        "Other A.",
        [
            rlz("RLZ-1A9CAN", "INV-002A1G", anc(cr, cb, "src/OtherA.tsx", _lr(1, 2)), "support"),
            rlz("RLZ-F8RE1G", "INV-8THER1", anc(cr, cb, "src/OtherA.tsx", _lr(3, 4))),
        ],
    )
    m |= cards(
        "src/OtherB.tsx",
        "Other B.",
        [rlz("RLZ-Q50PP6", "INV-002A1G", anc(cr, cb, "src/OtherB.tsx", _lr(1, 2)), "support")],
    )
    m |= {
        "knowledge/invariants/INV-AAAAAA-gate.json": inv_doc(
            "INV-AAAAAA", "Gate requires positive input."
        ),
        "knowledge/invariants/INV-BBBBBB-depart.json": inv_doc("INV-BBBBBB", "Departing sibling."),
        "knowledge/invariants/INV-002A1G-catalog.json": inv_doc(
            "INV-002A1G", "Catalog controls stay synchronized."
        ),
        "knowledge/invariants/INV-8THER1-foreign.json": inv_doc(
            "INV-8THER1", "Unrelated foreign rule."
        ),
        "knowledge/families/FAM-AAAAAA-group.json": fam_doc(
            "FAM-AAAAAA",
            "Gate Family",
            "Gate enforces positive.",
            ["INV-AAAAAA", "INV-BBBBBB"],
            ["pkg"],
        ),
    }
    return m


def seed_s2_world(tmp_path: Path) -> HardenedWorld:
    world = seed_world(
        tmp_path / "s2",
        {
            "pkg/gate.py": "def gate(x: int) -> bool:\n    return x > 0\n",
            "src/RoleLaunchFeatures.tsx": "export function launch() {\n  return 1;\n}\n",
            "src/OtherA.tsx": "export const a = 1;\nexport const b = 2;\nexport const c = 3;\nexport const d = 4;\n",
            "src/OtherB.tsx": "export const e = 1;\nexport const f = 2;\n",
        },
        _s2_mem_files,
    )
    att1 = leaf_write_report(
        world.contract,
        WriteSubmission(
            document={
                "entries": [],
                "records": [
                    {
                        "key": "FAM-AAAAAA",
                        "kind": "family",
                        "id": "FAM-AAAAAA",
                        "fields": {
                            "guarantee": "Gate strictly enforces x >= 1.",
                            "members": ["INV-AAAAAA"],
                        },
                        "keep": ["title", "routes", "admission"],
                    }
                ],
                "history": [
                    hrow(
                        "FAM-AAAAAA",
                        "changed",
                        "Attempt 1 strengthened gate family.",
                        effect="strengthen",
                        examined=["INV-AAAAAA", "INV-BBBBBB"],
                    )
                ],
            },
            handoff_path="att1.json",
            authorization_ref=LEAF_ID,
            commit=True,
        ),
    )
    assert not isinstance(att1, str) and att1.state == "written", att1
    fx.write_text(world.code_wt / "pkg/gate.py", "def gate(x: int) -> bool:\n    return x >= 1\n")
    fx.write_text(
        world.code_wt / "src/RoleLaunchFeatures.tsx",
        "export function launch() {\n  return syncCatalog();\n}\n",
    )
    fx.write_text(
        world.code_wt / "src/grammar/CatalogFeatureControl.tsx",
        "export function CatalogFeatureControl() {\n  return 'synced';\n}\n",
    )
    return world


def seed_s5_world(tmp_path: Path) -> HardenedWorld:
    def _mem(cr: Path, cb: str) -> dict[str, str]:
        m: dict[str, str] = {"onboarding/overview.md": "# Root\n\n## Purpose\n\nRoot.\n"}
        m |= cards(
            "src/old/a.py",
            "Old A.",
            [
                rlz(
                    "RLZ-111111",
                    "INV-111111",
                    anc(cr, cb, "src/old/a.py", {"kind": "symbol", "name": "f_a"}),
                )
            ],
        )
        m |= cards(
            "src/newpkg/ext.py",
            "Ext.",
            [
                rlz(
                    "RLZ-333331",
                    "INV-333333",
                    anc(cr, cb, "src/newpkg/ext.py", {"kind": "symbol", "name": "base_ext"}),
                )
            ],
        )
        m |= cards(
            "src/newpkg/brand_new.py",
            "New.",
            [
                rlz(
                    "RLZ-333332",
                    "INV-333333",
                    anc(cr, cb, "src/newpkg/brand_new.py", {"kind": "symbol", "name": "base_bn"}),
                )
            ],
        )
        m |= {
            "knowledge/invariants/INV-111111-one.json": inv_doc("INV-111111", "Rule one holds."),
            "knowledge/invariants/INV-222222-two.json": inv_doc("INV-222222", "Rule two holds."),
            "knowledge/invariants/INV-333333-cov.json": inv_doc(
                "INV-333333", "Base stub stays stable."
            ),
            "knowledge/families/FAM-P01001-grp.json": fam_doc(
                "FAM-P01001",
                "Route Group",
                "Old-route rules hold.",
                ["INV-111111", "INV-222222"],
                ["src/old"],
            ),
        }
        return m

    world = seed_world(
        tmp_path / "s5",
        {
            "src/old/a.py": "def f_a() -> int:\n    return 1\n",
            "src/old/b.py": "def f_b() -> int:\n    return 2\n",
            "src/newpkg/ext.py": "def base_ext() -> int:\n    return 0\n",
            "src/newpkg/brand_new.py": "def base_bn() -> int:\n    return 0\n",
        },
        _mem,
    )
    fx.write_text(
        world.code_wt / "src/newpkg/ext.py",
        "def base_ext() -> int:\n    return 0\n\n\ndef ext_rule() -> int:\n    return 1\n",
    )
    fx.write_text(
        world.code_wt / "src/newpkg/brand_new.py",
        "def base_bn() -> int:\n    return 0\n\n\ndef brand_new() -> int:\n    return 9\n",
    )
    return world


def seed_s6_world(tmp_path: Path, name: str) -> HardenedWorld:
    world = seed_world(
        tmp_path / name,
        {"src/app.py": "def run() -> int:\n    return 1\n"},
        lambda _c, _b: {
            "onboarding/overview.md": "# Root\n\n## Purpose\n\nRoot.\n",
            **cards("src/app.py", "App."),
        },
    )
    fx.write_text(world.code_wt / "src/app.py", "def run() -> int:\n    return 2\n")
    return world


def seed_s7_world(tmp_path: Path) -> HardenedWorld:
    def _mem(cr: Path, cb: str) -> dict[str, str]:
        m: dict[str, str] = {"onboarding/overview.md": "# Root\n\n## Purpose\n\nRoot.\n"}
        m |= cards(
            "src/a.py",
            "Mod A.",
            [
                rlz(
                    "RLZ-A10001",
                    "INV-A10001",
                    anc(cr, cb, "src/a.py", {"kind": "symbol", "name": "fn_a"}),
                )
            ],
        )
        m |= cards(
            "src/b.py",
            "Mod B.",
            [
                rlz(
                    "RLZ-B10001",
                    "INV-B10001",
                    anc(cr, cb, "src/b.py", {"kind": "symbol", "name": "fn_b"}),
                )
            ],
        )
        m |= {
            "knowledge/invariants/INV-A10001-a.json": inv_doc("INV-A10001", "A stays positive."),
            "knowledge/invariants/INV-B10001-b.json": inv_doc("INV-B10001", "B stays positive."),
        }
        return m

    world = seed_world(
        tmp_path / "s7",
        {
            "src/a.py": "def fn_a(x: int) -> int:\n    return x + 1\n",
            "src/b.py": "def fn_b(x: int) -> int:\n    return x + 2\n",
        },
        _mem,
    )
    fx.write_text(world.code_wt / "src/a.py", "def fn_a(x: int) -> int:\n    return x + 10\n")
    fx.write_text(world.code_wt / "src/b.py", "def fn_b(x: int) -> int:\n    return x + 20\n")
    return world


def write_s7_verdict(
    world: HardenedWorld,
    ckpt_path: Path,
    name: str,
    directives: Sequence[RepairDirective],
    *,
    review_round: int = 1,
) -> Path:
    vmd = world.root / f"{name}.md"
    vtxt = f"# Memory Review — Round {review_round}\n\n**Verdict:** BLOCK\n- MF-1: Fix.\n"
    vmd.write_text(vtxt, encoding="utf-8")
    cdoc, mt = json.loads(ckpt_path.read_text("utf-8")), capture_live_tree(world.mem_wt)
    st = fx.make_review_state(mt, rounds=review_round, actionable=True)
    rds = [
        r.model_copy(update={"verdictRef": f"{name}.md"}) if i == len(st.recordedRounds) - 1 else r
        for i, r in enumerate(st.recordedRounds)
    ]
    fx.write_mem_state(
        world.task_dir,
        st.model_copy(
            update={
                "recordedRounds": rds,
                "remainingFindingIds": ["MF-1"],
                "baselineFindings": [
                    ReviewFinding(findingId="MF-1", description="Fix.", directives=list(directives))
                ],
            }
        ),
    )
    return fx.write_json(
        world.root / f"{name}.json",
        {
            "schema": "ar-curation-repair-verdict/v1",
            "leafId": str(cdoc["leafId"]),
            "contractPath": str(cdoc["contractPath"]),
            "receiptRequestId": str(cdoc["receiptRequestId"]),
            "receiptAgentId": str(cdoc["receiptAgentId"]),
            "reviewRound": review_round,
            "repairRound": review_round + 1,
            "expectedMemoryTree": mt,
            "expectedCodeTree": capture_live_tree(world.code_wt),
            "checkpointPath": ckpt_path.as_posix(),
            "verdictRef": f"{name}.md",
            "verdictFilePath": vmd.as_posix(),
            "verdictFileSha256": hashlib.sha256(vtxt.encode("utf-8")).hexdigest(),
            "verdictFileText": vtxt,
            "remainingFindingIds": ["MF-1"],
            "allSealedFindingIds": ["MF-1"],
            "sealedFindings": [
                {
                    "findingId": "MF-1",
                    "description": "Fix.",
                    "directives": [d.model_dump(mode="json") for d in directives],
                }
            ],
        },
    )
