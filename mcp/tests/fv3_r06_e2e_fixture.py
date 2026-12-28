"""Paired Git/memory fixture, Bend2 runner handle, and formal artifact helpers for E2E suites."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.application.knowledge_gate import evaluate_leaf_gate, memo
from agents_remember.application.knowledge_gate.landing import landing_verdict
from agents_remember.application.knowledge_worklist.code import CodeTrees
from agents_remember.application.knowledge_worklist.leaf import CandidateTrees
from agents_remember.application.verification import VerificationCheckRequest, verification_check
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.mcp.tools.knowledge import ReadToolRequest, knowledge_read_payload
from agents_remember.memory_quality.verification import (
    RECEIPT_FILENAME,
    TOOLCHAIN_DIRNAME,
    CheckExecutionRequest,
    directory_tree_sha256,
    file_sha256,
    load_toolchain_manifest,
    run_verification_check,
)
from agents_remember.models.knowledge_files import canonical_text, record_path
from agents_remember.models.knowledge_files.formal import (
    FormalReplayAttestation,
    FormalReplayRun,
    FormalRunnerRole,
    formal_bytes_sha256,
)
from agents_remember.models.verification import (
    InstallReceipt,
    ToolchainManifest,
    VerificationCheckResult,
)
from agents_remember.tasks import TaskDocument, read_task_doc, write_task_doc
from agents_remember.tasks.document import SubTaskRef
from agents_remember.tasks.route_review import ReviewRound, ReviewState
from agents_remember.worktrees.knowledge_gate import close_owner_history
from agents_remember.worktrees.modules.git import worktree_candidate_tree
from agents_remember.worktrees.review_fact_source import leaf_review_fact
from agents_remember.worktrees.services import LandingGateRequest
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

__all__ = [
    "CODE_BAL",
    "CODE_EXC",
    "CODE_LAT",
    "REPO_ID",
    "TASK_NAME",
    "FormalArtifactSpec",
    "FormalRunnerHandle",
    "LeafHandle",
    "RepoFixture",
    "build_fixture",
    "commit_files",
    "ensure_history_open",
    "git",
    "make_offline_runner",
    "read_mcp_record",
    "record_replay_and_close_history",
    "run_and_write_formal_package",
    "sidecar_doc",
]

REPO_ID = "demo"
TASK_NAME = "261222_fv6_e2e"
CODE_BAL = "pkg/balance.py"
CODE_LAT = "pkg/later.py"
CODE_EXC = "pkg/excepted.py"
_STUB_EMITTED = (
    "# BendTT emitted output\nsmoke__add__zero : @x:Nat. {Nat.add(x, 0n) == x : Nat} =\n  @x. x\n"
)


@dataclass(frozen=True)
class FormalRunnerHandle:
    """Uniform Bend2 + BendTT check runner backed by either real binaries or an offline stub."""

    cache_root: Path
    manifest: ToolchainManifest | None
    positive_source: str
    negative_source: str
    declaration_name: str
    resolution_id: str

    def check(
        self,
        package_path: Path,
        *,
        memory_root: Path,
        negative_control_path: Path | None,
        runner_role: FormalRunnerRole = "curator",
    ) -> VerificationCheckResult:
        if self.manifest is None:
            return verification_check(
                VerificationCheckRequest(
                    package_path=package_path,
                    memory_root=memory_root,
                    negative_control_path=negative_control_path,
                    runner_role=runner_role,
                    cache_root=self.cache_root,
                )
            )
        return run_verification_check(
            CheckExecutionRequest(
                package_path=package_path,
                memory_root=memory_root,
                negative_control_path=negative_control_path,
                runner_role=runner_role,
                cache_root=self.cache_root,
                manifest=self.manifest,
                platform_id="linux-x64",
            )
        )


def _write_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def make_offline_runner(tmp_path: Path) -> FormalRunnerHandle:
    """Build a deterministic offline stub Bend2 + BendTT toolchain in ``tmp_path``."""
    packaged = load_toolchain_manifest()
    cache_root = tmp_path / "offline-verification-cache"
    tc = cache_root / TOOLCHAIN_DIRNAME
    bend_script = (
        "import sys\n"
        "from pathlib import Path\n"
        "entry = Path(sys.argv[1])\n"
        "out = Path(sys.argv[3])\n"
        "text = entry.read_text(encoding='utf-8')\n"
        "if 'smoke_false' in text or '0n == 1n' in text:\n"
        "    print('SOME PROOFS FAIL\\nError:\\n- expected : Nat\\n- observed : U32', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        f"out.write_text({_STUB_EMITTED!r}, encoding='utf-8')\n"
    )
    bend_bin = _write_executable(tc / "bend" / "bin" / "bend", bend_script)
    bendtt_bin = _write_executable(tc / "bin" / "bendtt", "print('ALL PROOFS CHECK')\n")
    base_bend = tc / "bend" / "bend2" / "base.bend"
    base_bend.parent.mkdir(parents=True, exist_ok=True)
    base_bend.write_text("type Nat = 0n | 1n+p\n", encoding="utf-8")
    bendtt_lean = tc / "bend" / "bend2" / "bendtt.lean"
    bendtt_lean.write_text("-- stub bendtt.lean\n", encoding="utf-8")
    effs_dir = tc / "bend" / "bend2" / "effs"
    effs_dir.mkdir(parents=True, exist_ok=True)
    (effs_dir / "io.bend").write_text("# eff\n", encoding="utf-8")

    smoke_sha = formal_bytes_sha256(_STUB_EMITTED.encode("utf-8"))
    manifest = ToolchainManifest.model_validate(
        {
            "schema": "ar-verification-toolchain-manifest/v1",
            "engine": "bend2",
            "platform": "linux-x64",
            "resolutionId": packaged.resolutionId,
            "bend": {
                "version": packaged.bend.version,
                "gitRevision": packaged.bend.gitRevision,
                "url": "https://example.invalid/bend.tar.gz",
                "archiveSha256": formal_bytes_sha256(b"offline-bend-archive"),
                "binaryRelativePath": "bend/bin/bend",
                "binarySha256": file_sha256(bend_bin),
                "baseBendRelativePath": "bend/bend2/base.bend",
                "baseBendSha256": file_sha256(base_bend),
                "bendttLeanRelativePath": "bend/bend2/bendtt.lean",
                "bendttLeanSha256": file_sha256(bendtt_lean),
                "effsRelativePath": "bend/bend2/effs",
                "effsTreeSha256": directory_tree_sha256(effs_dir),
            },
            "lean": {
                "version": packaged.lean.version,
                "url": "https://example.invalid/lean.tar.zst",
                "archiveSha256": formal_bytes_sha256(b"offline-lean-archive"),
                "leanRelativePath": "lean/bin/lean",
                "leancRelativePath": "lean/bin/leanc",
            },
            "smoke": {
                "positiveSource": packaged.smoke.positiveSource,
                "expectedSmokeEmittedSha256": smoke_sha,
                "expectedSmokeDeclarations": list(packaged.smoke.expectedSmokeDeclarations),
                "falseControlSource": packaged.smoke.falseControlSource,
            },
        }
    )
    receipt = InstallReceipt(
        resolutionId=manifest.resolutionId,
        engine=manifest.engine,
        platform=manifest.platform,
        bootstrappedAt="2026-12-28T08:00:00+00:00",
        bendBinaryPath="toolchain/bend/bin/bend",
        bendBinarySha256=manifest.bend.binarySha256,
        baseBendPath="toolchain/bend/bend2/base.bend",
        baseBendSha256=manifest.bend.baseBendSha256,
        bendttLeanPath="toolchain/bend/bend2/bendtt.lean",
        bendttLeanSha256=manifest.bend.bendttLeanSha256,
        effsPath="toolchain/bend/bend2/effs",
        effsTreeSha256=manifest.bend.effsTreeSha256,
        kernelBinaryPath="toolchain/bin/bendtt",
        kernelBinarySha256=file_sha256(bendtt_bin),
        smokeEmittedSha256=smoke_sha,
        smokePassed=True,
        falseControlRejected=True,
    )
    (cache_root / RECEIPT_FILENAME).write_text(
        json.dumps(receipt.to_payload(), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return FormalRunnerHandle(
        cache_root=cache_root,
        manifest=manifest,
        positive_source=packaged.smoke.positiveSource,
        negative_source=packaged.smoke.falseControlSource,
        declaration_name=packaged.smoke.expectedSmokeDeclarations[0],
        resolution_id=packaged.resolutionId,
    )


def git(root: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1"},
    )
    if res.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {res.stderr.strip()}")
    return res.stdout.strip()


def _init_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "e2e@example.invalid")
    git(root, "config", "user.name", "fv6 e2e")


def commit_files(
    root: Path,
    files: Mapping[str, str | bytes | None],
    message: str,
    *,
    code_commit: str | None = None,
) -> str:
    for rel, content in files.items():
        target = root / rel
        if content is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_text(content, encoding="utf-8")
    git(root, "add", "-A")
    full = message if code_commit is None else f"{message}\n\nCode-Commit: {code_commit}"
    git(root, "commit", "-q", "--allow-empty", "-m", full)
    return git(root, "rev-parse", "HEAD")


def _symbol_anchor(code_repo: Path, rel: str, symbol: str) -> dict[str, Any]:
    blob = git(code_repo, "rev-parse", f"HEAD:{rel}")
    tree = git(code_repo, "rev-parse", "HEAD^{tree}")
    locator = {"kind": "symbol", "name": symbol}
    resolved = CodeTrees.open(code_repo, tree, tree).resolve(rel, locator, blob, blob)
    assert resolved is not None
    return {"locator": locator, "blob": blob, "content": resolved.content}


def _inv_doc(inv_id: str, statement: str) -> dict[str, Any]:
    return {
        "schema": "ar-invariant/v1",
        "id": inv_id,
        "revision": 1,
        "origin": {"task": "261222-FV6", "leaf": "261222-FV6-L0"},
        "statement": statement,
        "applicability": "All ledger calls.",
        "conditions": [],
        "exclusions": [],
        "supersedes": [],
        "admission": {
            "criteria": ["prevents_costly_mistake"],
            "justification": "Prevents ledger state corruption.",
        },
    }


def sidecar_doc(rel: str, rlz_id: str, inv_id: str, anchor: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": "ar-onboarding-file/v1",
        "path": rel,
        "references": {},
        "realizes": [
            {
                "id": rlz_id,
                "invariant": inv_id,
                "anchor": anchor,
                "role": "primary-authority",
                "rationale": f"Realizes {inv_id}.",
            }
        ],
    }


@dataclass
class LeafHandle:
    leaf_id: str
    slug: str
    code_wt: Path
    mem_wt: Path
    wt_group: Path
    leaf_json: Path
    contract: WorktreeContract
    code_base: str
    mem_base: str

    def capture(self, scratch: Path) -> CandidateTrees:
        scratch.mkdir(parents=True, exist_ok=True)
        return CandidateTrees(
            code=worktree_candidate_tree(self.code_wt, scratch / f"{self.slug}-code.idx"),
            memory=worktree_candidate_tree(self.mem_wt, scratch / f"{self.slug}-mem.idx"),
        )


@dataclass
class RepoFixture:
    root: Path
    coord: Path
    code_repo: Path
    mem_repo: Path
    task_root: Path
    config: McpRuntimeConfig
    code_head: str
    mem_head: str

    def open_leaf(
        self,
        leaf_id: str,
        slug: str,
        *,
        proof_required: tuple[str, ...] = (),
    ) -> LeafHandle:
        wt_group = self.coord / "worktrees" / REPO_ID / f"{slug}-ar"
        code_wt = wt_group / "code"
        mem_wt = wt_group / "memory"
        wt_group.mkdir(parents=True, exist_ok=True)
        git(self.code_repo, "worktree", "add", "-q", "-b", f"ar/{slug}", str(code_wt), "main")
        git(self.mem_repo, "worktree", "add", "-q", "-b", f"ar/{slug}", str(mem_wt), "main")
        code_base = git(self.code_repo, "rev-parse", "main")
        mem_base = git(self.mem_repo, "rev-parse", "main")

        master_json = self.task_root / "task.json"
        master_doc = read_task_doc(master_json)
        subtasks = list(master_doc.subTasks)
        if not any(s.number == leaf_id for s in subtasks):
            subtasks.append(SubTaskRef(number=leaf_id, name=slug, file=f"{slug}.md"))
            write_task_doc(self.task_root, master_doc.model_copy(update={"subTasks": subtasks}))

        leaf_doc = TaskDocument(
            id=leaf_id,
            slug=slug,
            title=f"Leaf {leaf_id}",
            kind="subTask",
            repo=REPO_ID,
            master="task.md",
            createdAt="2026-12-28T08:00:00Z",
            objective=f"Verify formal scenario {slug}.",
            requirements=["Verify end-to-end formal proof behavior."],
            proofRequiredTargets=proof_required,
        )
        leaf_json, _ = write_task_doc(self.task_root, leaf_doc)
        cpath = self.task_root / "enclosures" / leaf_id.lower() / "series-contract.md"
        cpath.parent.mkdir(parents=True, exist_ok=True)
        cpath.write_text(
            "---\nschema: ar-series-contract/v1\nschemaVersion: 1.0\nkind: leaf\n"
            f"task_id: 261222-FV6\ntask_name: {TASK_NAME}\nrepo_name: {REPO_ID}\n"
            "workflow_kind: light-task\nmemory_mode: external\ncoordination:\n"
            f"  root: {self.coord}\n  task_root: {self.task_root}\n"
            f"  series_contract_path: {cpath}\n  task_artifact: {self.task_root / 'task.md'}\n"
            f"  worktree_group: {wt_group}\n  leaf_id: {leaf_id}\n"
            f"  parent_task_name: {TASK_NAME}\ncode:\n"
            f"  repo_path: {self.code_repo}\n  source_branch: main\n  work_branch: ar/{slug}\n"
            f"  base_commit: {code_base}\n  worktree: {code_wt}\nmemory:\n"
            f"  mode: external\n  repo_path: {self.mem_repo}\n  source_branch: main\n"
            f"  work_branch: ar/{slug}\n  base_commit: {mem_base}\n"
            f"  worktree: {mem_wt}\n  ledger: {mem_wt / 'memory.md'}\n---\n",
            encoding="utf-8",
        )
        return LeafHandle(
            leaf_id=leaf_id,
            slug=slug,
            code_wt=code_wt,
            mem_wt=mem_wt,
            wt_group=wt_group,
            leaf_json=leaf_json,
            contract=load_contract(cpath),
            code_base=code_base,
            mem_base=mem_base,
        )

    def land_leaf_and_dispose(self, leaf: LeafHandle, *, code_changed: bool) -> tuple[str, str]:
        if code_changed:
            code_commit = commit_files(leaf.code_wt, {}, f"{leaf.leaf_id} code")
        else:
            code_commit = leaf.code_base
        mem_commit = commit_files(
            leaf.mem_wt, {}, f"{leaf.leaf_id} memory", code_commit=code_commit
        )
        verdict = landing_verdict(
            LandingGateRequest(
                memory_repository=self.mem_repo,
                memory_commit=mem_commit,
                memory_bases=(leaf.mem_base,),
                code_repository=self.code_repo,
                code_commit=code_commit,
                code_base=leaf.code_base,
            )
        )
        assert verdict.findings == (), f"landing blocked: {verdict.findings}"
        if code_changed:
            git(self.code_repo, "merge", "--ff-only", code_commit)
        git(self.mem_repo, "merge", "--ff-only", mem_commit)
        self.code_head = code_commit
        self.mem_head = mem_commit
        git(self.code_repo, "worktree", "remove", "--force", str(leaf.code_wt))
        git(self.mem_repo, "worktree", "remove", "--force", str(leaf.mem_wt))
        git(self.code_repo, "branch", "-D", f"ar/{leaf.slug}")
        git(self.mem_repo, "branch", "-D", f"ar/{leaf.slug}")
        shutil.rmtree(leaf.wt_group, ignore_errors=True)
        return code_commit, mem_commit


def build_fixture(tmp_path: Path) -> RepoFixture:
    memo.GATE_MEMO.clear()
    coord = tmp_path / "coord"
    code_repo = tmp_path / REPO_ID
    mem_repo = coord / "memory-repos" / f"ar-{REPO_ID}"
    _init_repo(code_repo)
    _init_repo(mem_repo)
    code_base = commit_files(
        code_repo,
        {
            CODE_BAL: "def transfer(x: int) -> int:\n    return x\n",
            CODE_LAT: "def settle(x: int) -> int:\n    return x\n",
            CODE_EXC: "def guard_exc(x: int) -> int:\n    return x\n",
        },
        "base code",
    )
    mem_files: dict[str, str | bytes] = {
        "knowledge/layout.json": canonical_text(
            {"schema": "ar-memory-layout/v2", "conversion": "v2"}
        ),
        "onboarding/overview.md": "# Overview\n\n## What This Repo Is\n\nFormal E2E fixture.\n",
        "onboarding/overview.json": canonical_text(
            {"schema": "ar-onboarding-route/v1", "path": ".", "references": {}}
        ),
        f"onboarding/{CODE_BAL}.md": f"# {CODE_BAL}\n\n## Purpose\n\nBalance transfers.\n",
        f"onboarding/{CODE_BAL}.json": canonical_text(
            sidecar_doc(
                CODE_BAL,
                "RLZ-FV0601",
                "INV-FV0601",
                _symbol_anchor(code_repo, CODE_BAL, "transfer"),
            )
        ),
        f"onboarding/{CODE_LAT}.md": f"# {CODE_LAT}\n\n## Purpose\n\nSettlement.\n",
        f"onboarding/{CODE_LAT}.json": canonical_text(
            sidecar_doc(
                CODE_LAT,
                "RLZ-FV0602",
                "INV-FV0602",
                _symbol_anchor(code_repo, CODE_LAT, "settle"),
            )
        ),
        f"onboarding/{CODE_EXC}.md": f"# {CODE_EXC}\n\n## Purpose\n\nException guard.\n",
        f"onboarding/{CODE_EXC}.json": canonical_text(
            sidecar_doc(
                CODE_EXC,
                "RLZ-FV0603",
                "INV-FV0603",
                _symbol_anchor(code_repo, CODE_EXC, "guard_exc"),
            )
        ),
        record_path("invariant", "INV-FV0601", "balance"): canonical_text(
            _inv_doc("INV-FV0601", "Transfers conserve balance.")
        ),
        record_path("invariant", "INV-FV0602", "later"): canonical_text(
            _inv_doc("INV-FV0602", "Settlement preserves totals.")
        ),
        record_path("invariant", "INV-FV0603", "excepted"): canonical_text(
            _inv_doc("INV-FV0603", "Exception guard preserves totals.")
        ),
        record_path("assumption", "ASM-FV0602", "saved-premise"): canonical_text(
            {
                "schema": "ar-assumption/v1",
                "id": "ASM-FV0602",
                "revision": 1,
                "origin": {"task": "261222-FV6", "leaf": "261222-FV6-L0"},
                "links": [],
                "proposition": "Settlement inputs are non-negative naturals.",
                "basis": "Checked in saved memory from prior landed task.",
            }
        ),
    }
    mem_base = commit_files(mem_repo, mem_files, "base memory", code_commit=code_base)
    task_root = coord / "tasks" / REPO_ID / TASK_NAME
    write_task_doc(
        task_root,
        TaskDocument(
            id="261222-FV6",
            slug="task",
            title="FV6 Formal E2E Master",
            kind="master",
            repo=REPO_ID,
            createdAt="2026-12-28T08:00:00Z",
            objective="Exercise formal workflows end-to-end.",
            requirements=["Verify all 5 formal workflows."],
        ),
    )
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "coordinationRoot": coord.as_posix(),
                "workspaceRoot": tmp_path.as_posix(),
                "transcriptRoot": (coord / "logs").as_posix(),
                "repositories": {REPO_ID: {}},
            }
        ),
        encoding="utf-8",
    )
    config = McpRuntimeConfig(
        config_path=settings_path,
        coordination_root=coord,
        workspace_root=tmp_path,
        transcript_root=coord / "logs",
        repositories={
            REPO_ID: RepositoryScope(repo_id=REPO_ID, path=code_repo, memory_root=mem_repo)
        },
    )
    return RepoFixture(
        root=tmp_path,
        coord=coord,
        code_repo=code_repo,
        mem_repo=mem_repo,
        task_root=task_root,
        config=config,
        code_head=code_base,
        mem_head=mem_base,
    )


@dataclass(frozen=True)
class FormalArtifactSpec:
    ppk_id: str
    fcl_id: str
    inv_id: str
    asm_ids: tuple[str, ...]
    code_scope: tuple[str, ...]
    source_rel: str
    slug: str
    source_text: str
    exception: dict[str, Any] | None = None


def run_and_write_formal_package(
    leaf: LeafHandle,
    runner: FormalRunnerHandle,
    spec: FormalArtifactSpec,
    *,
    expect_pass: bool = True,
) -> tuple[Path, VerificationCheckResult]:
    src_path = leaf.mem_wt / spec.source_rel
    src_path.parent.mkdir(parents=True, exist_ok=True)
    src_bytes = spec.source_text.encode("utf-8")
    src_path.write_bytes(src_bytes)
    nc_path = leaf.wt_group / f"nc-{spec.slug}.bend"
    nc_path.write_text(runner.negative_source, encoding="utf-8")

    ppk_path = leaf.mem_wt / record_path("proof_package", spec.ppk_id, spec.slug)
    ppk_path.parent.mkdir(parents=True, exist_ok=True)
    base_ppk = {
        "schema": "ar-proof-package/v1",
        "id": spec.ppk_id,
        "revision": 1,
        "origin": {"task": "261222-FV6", "leaf": leaf.leaf_id},
        "title": f"Proof package {spec.ppk_id}",
        "engine": "bend2",
        "toolchainResolutionId": runner.resolution_id,
        "entrypoint": spec.source_rel,
        "sourceFiles": [{"path": spec.source_rel, "sha256": formal_bytes_sha256(src_bytes)}],
    }
    ppk_path.write_text(canonical_text(base_ppk), encoding="utf-8")

    check_res = runner.check(
        ppk_path, memory_root=leaf.mem_wt, negative_control_path=nc_path, runner_role="curator"
    )
    if expect_pass:
        assert check_res.ok is True, f"Curator check failed: {check_res.detail}"
        assert check_res.evidence is not None
        assert check_res.evidence.negativeControlPassed is True
        decl = next(
            d for d in check_res.evidence.checkedDeclarations if d.name == runner.declaration_name
        )
        decl_digest = decl.declarationDigest
        latest_run = check_res.evidence.model_dump(mode="json", by_alias=True)
    else:
        assert check_res.ok is False, "Expected negative-control Bend2 proof to fail"
        decl_digest = formal_bytes_sha256(b"failed-decl")
        if check_res.evidence is not None:
            latest_run = check_res.evidence.model_dump(mode="json", by_alias=True)
        else:
            latest_run = {
                "outcome": "failed",
                "executedAt": "2026-12-28T09:00:00+00:00",
                "resolutionId": check_res.resolutionId or runner.resolution_id,
                "sourceClosureSha256": check_res.sourceClosureSha256
                or formal_bytes_sha256(src_bytes),
                "emittedBendttSha256": check_res.emittedBendttSha256 or formal_bytes_sha256(b""),
                "kernelBinarySha256": check_res.kernelBinarySha256
                or formal_bytes_sha256(b"kernel"),
                "negativeControlPassed": False,
                "runnerRole": "curator",
                "checkedDeclarations": [
                    {
                        "name": runner.declaration_name,
                        "emittedName": runner.declaration_name,
                        "declarationDigest": decl_digest,
                    }
                ],
            }

    ppk_doc = {**base_ppk, "latestRun": latest_run}
    ppk_path.write_text(canonical_text(ppk_doc), encoding="utf-8")

    fcl_doc: dict[str, Any] = {
        "schema": "ar-formal-claim/v1",
        "id": spec.fcl_id,
        "revision": 1,
        "origin": {"task": "261222-FV6", "leaf": leaf.leaf_id},
        "title": f"Claim {spec.fcl_id}",
        "packageId": spec.ppk_id,
        "declarationName": runner.declaration_name,
        "declarationDigest": decl_digest,
        "covers": {
            "targetId": spec.inv_id,
            "targetRevision": 1,
            "clauseSummary": f"Proves {spec.inv_id}.",
        },
        "assumptions": list(spec.asm_ids),
        "codeScope": list(spec.code_scope),
        "dependsOnClaims": [],
    }
    if spec.exception is not None:
        fcl_doc["exception"] = spec.exception
    fcl_path = leaf.mem_wt / record_path("formal_claim", spec.fcl_id, spec.slug)
    fcl_path.parent.mkdir(parents=True, exist_ok=True)
    fcl_path.write_text(canonical_text(fcl_doc), encoding="utf-8")
    return ppk_path, check_res


def record_replay_and_close_history(
    fix: RepoFixture,
    leaf: LeafHandle,
    ppk_id: str,
    replay: VerificationCheckResult,
    candidate: CandidateTrees,
) -> None:
    assert replay.ok and replay.evidence is not None
    verdict_rel = f"notes/reports/{leaf.slug}-mem-pass.md"
    verdict_path = fix.task_root / verdict_rel
    verdict_path.parent.mkdir(parents=True, exist_ok=True)
    verdict_path.write_text("# Memory PASS with formal replay\n", encoding="utf-8")
    att = FormalReplayAttestation(
        confirmed=True,
        runs=(
            FormalReplayRun(
                packageId=ppk_id,
                packageRevision=1,
                sourceClosureSha256=replay.evidence.sourceClosureSha256,
                emittedBendttSha256=replay.evidence.emittedBendttSha256,
                resolutionId=replay.evidence.resolutionId,
                outcome="passed",
                negativeControlPassed=replay.evidence.negativeControlPassed,
                correspondenceReviewed=True,
            ),
        ),
    )
    doc = read_task_doc(leaf.leaf_json)
    mem_round = ReviewRound(
        round=1,
        kind="memory",
        verdict="pass",
        verdictRef=verdict_rel,
        memoryTree=candidate.memory,
        findingsRemain=False,
        formalReplay=att,
    )
    write_task_doc(
        fix.task_root,
        doc.model_copy(
            update={"memoryReviewState": ReviewState(round=1, recordedRounds=[mem_round])}
        ),
    )
    strict = evaluate_leaf_gate(leaf.contract, candidate, persist_worklist=False)
    assert strict is not None and strict.ok is True, strict.refusal() if strict else "none"
    review_fact = leaf_review_fact(leaf.contract)
    assert review_fact is not None and review_fact.formal_replay is not None
    close_owner_history(leaf.mem_wt, leaf.leaf_id, review=review_fact)


def read_mcp_record(
    fix: RepoFixture, record_id: str, memory_root: Path | None = None
) -> dict[str, Any]:
    return knowledge_read_payload(
        ReadToolRequest(
            memory_root=str(memory_root or fix.mem_repo),
            view="record",
            record_id=record_id,
            compact=False,
        ),
        workspace_root=str(fix.root),
        coordination_root=str(fix.coord),
        repositories=fix.config.repositories,
    )


def ensure_history_open(leaf: LeafHandle, rows: list[dict[str, Any]] | None = None) -> None:
    hpath = leaf.mem_wt / "knowledge" / "history" / f"{leaf.leaf_id}.json"
    if hpath.is_file():
        return
    hpath.parent.mkdir(parents=True, exist_ok=True)
    hpath.write_text(
        canonical_text(
            {
                "schema": "ar-history/v1",
                "leaf": leaf.leaf_id,
                "closed": False,
                "rows": rows or [],
            }
        ),
        encoding="utf-8",
    )
