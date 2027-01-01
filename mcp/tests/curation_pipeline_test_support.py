"""Shared test doubles and repository fixtures for guided curation pipeline tests."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import TracebackType
from typing import Any

from agents_remember.application.curation_pipeline.ar_bridge import (
    BridgeStats,
)
from agents_remember.application.curation_pipeline.config import (
    PipelineARSettings,
    PipelineConfig,
)
from agents_remember.application.curation_pipeline.stage0.prep import (
    Stage0State,
)
from agents_remember.application.knowledge_worklist.code import CodeTrees
from agents_remember.kernel.git_command import run_git
from agents_remember.models.curation_pipeline import LLMCallRequest, LLMCallResult
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.tasks import TaskDocument, write_task_doc
from agents_remember.worktrees.worktree_contract import (
    ContractTask,
    LeafIdentity,
    RepoBranchPlan,
    default_contract,
    write_contract,
)


@dataclass
class _ScriptedBackend:
    """In-memory ``CurationModelBackend`` double returning scripted JSON payloads."""

    replies: list[dict[str, Any] | LLMCallResult]
    budget: int = 128_000
    max_output: int = 8_192
    max_batch: int = 16
    requests: list[LLMCallRequest] = field(default_factory=list)
    closed: bool = False

    @property
    def default_max_tokens(self) -> int:
        return self.max_output

    @property
    def max_items_per_batch(self) -> int:
        return self.max_batch

    def prompt_budget(self, reserve_output_tokens: int | None = None) -> int:
        del reserve_output_tokens
        return self.budget

    def profile_fingerprint(self) -> dict[str, Any]:
        return {
            "kind": "scripted",
            "model": "unit-test",
            "maxContext": self.budget + 12_288,
            "promptBudget": self.budget,
            "fingerprintSha256": "0" * 64,
        }

    def complete_json(self, request: LLMCallRequest) -> LLMCallResult:
        self.requests.append(request)
        nxt = self.replies.pop(0)
        if isinstance(nxt, LLMCallResult):
            return nxt
        return LLMCallResult(
            ok=True,
            raw_text=json.dumps(nxt),
            parsed_json=nxt,
            prompt_tokens=100,
            completion_tokens=40,
            elapsed_seconds=0.01,
        )

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> _ScriptedBackend:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc_type, exc, traceback
        self.close()


@dataclass
class _StubBridge:
    """Minimal in-memory AR bridge double for Stage 1 / Stage 3 / orchestrator tests."""

    memory_root: Path
    code_root: Path
    bundle: dict[str, Any] = field(
        default_factory=lambda: {
            "state": "complete",
            "obligations": {"worklistItems": []},
            "cardReferences": [],
        }
    )
    citation_replies: list[dict[str, Any]] = field(default_factory=lambda: [{"ok": True}])
    route_index_replies: list[dict[str, Any]] = field(default_factory=lambda: [{"ok": True}])
    write_replies: list[dict[str, Any]] = field(
        default_factory=lambda: [{"ok": True, "state": "written"}]
    )
    mqc_replies: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {
                "ok": True,
                "blockingCount": 0,
                "qualityChecklistStatus": "ready-for-closeout",
                "knowledgeGateSummary": {
                    "state": "pass",
                    "openItemCount": 0,
                    "violationCount": 0,
                },
            }
        ]
    )
    kic_replies: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {
                "ok": True,
                "state": "reported",
                "refusalCount": 0,
                "reportCount": 0,
                "violations": [],
            }
        ]
    )
    coherence_replies: list[dict[str, Any]] = field(default_factory=list)
    stats: BridgeStats = field(default_factory=BridgeStats)
    calls: list[tuple[str, Any]] = field(default_factory=list)
    transaction: Any = None
    runtime: Any = None
    untruncated_anchors_by_sidecar: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    @property
    def contract(self) -> Any:
        return type(
            "_Contract",
            (),
            {
                "leaf_id": "261210-GCP-L3",
                "repo_name": "agents-remember",
                "code_worktree": self.code_root,
                "memory_worktree": self.memory_root,
                "task_root": self.memory_root.parent,
            },
        )()

    def citation_fix(
        self, *, documents: list[str] | None = None, dry_run: bool = False
    ) -> dict[str, Any]:
        self.calls.append(("citation_fix", {"documents": documents, "dry_run": dry_run}))
        return (
            self.citation_replies.pop(0)
            if len(self.citation_replies) > 1
            else self.citation_replies[0]
        )

    def route_index_refresh(self, *, dry_run: bool = False) -> dict[str, Any]:
        self.calls.append(("route_index_refresh", {"dry_run": dry_run}))
        return (
            self.route_index_replies.pop(0)
            if len(self.route_index_replies) > 1
            else self.route_index_replies[0]
        )

    def build_bundle(self) -> dict[str, Any]:
        self.calls.append(("build_bundle", None))
        return self.bundle

    def write_handoff(self, handoff_path: Path, *, commit: bool) -> dict[str, Any]:
        self.calls.append(("write_handoff", {"path": handoff_path.name, "commit": commit}))
        return self.write_replies.pop(0) if len(self.write_replies) > 1 else self.write_replies[0]

    def memory_quality_check(self) -> dict[str, Any]:
        self.calls.append(("memory_quality_check", None))
        return self.mqc_replies.pop(0) if len(self.mqc_replies) > 1 else self.mqc_replies[0]

    def knowledge_integrity_check(self) -> dict[str, Any]:
        self.calls.append(("knowledge_integrity_check", None))
        return self.kic_replies.pop(0) if len(self.kic_replies) > 1 else self.kic_replies[0]

    def curator_coherence(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("curator_coherence", payload))
        return self.coherence_replies.pop(0)

    def untruncated_judgment_anchors(self, sidecar_path: str) -> list[dict[str, Any]]:
        self.calls.append(("untruncated_judgment_anchors", sidecar_path))
        return list(self.untruncated_anchors_by_sidecar.get(sidecar_path.lstrip("/"), ()))


def _make_cfg(tmp_path: Path) -> PipelineConfig:
    code_root = tmp_path / "code"
    memory_root = tmp_path / "memory"
    out_dir = tmp_path / "out"
    code_root.mkdir(parents=True, exist_ok=True)
    memory_root.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    contract = tmp_path / "series-contract.md"
    contract.write_text("# Contract\n", encoding="utf-8")
    return PipelineConfig(
        contract_path=contract,
        code_root=code_root,
        memory_root=memory_root,
        out_dir=out_dir,
        config_path=tmp_path / "settings.json",
        ar=PipelineARSettings(repo_id="agents-remember", coordination_root=tmp_path),
    )


def _make_stage0(
    *,
    bundle: dict[str, Any] | None = None,
    file_diffs: dict[str, str] | None = None,
    shared_prefix: str = "",
) -> Stage0State:
    diffs = file_diffs or {}
    return Stage0State(
        leaf_id="261210-GCP-L3",
        task_doc_rel_str="261210_guided-curation-pipeline/03_leaf.json",
        base_commit="abc123",
        bundle=bundle or {"obligations": {"worklistItems": []}, "cardReferences": []},
        pass1_citation_fix={"ok": True},
        file_diffs=diffs,
        changed_files=sorted(diffs),
        verified_test_nodeids={"mcp/tests/test_x.py": ["mcp/tests/test_x.py::test_ok"]},
        shared_prefix=shared_prefix,
        shared_diff_files=frozenset(diffs) if shared_prefix else frozenset(),
        shared_has_verified_tests=bool(shared_prefix),
    )


def _git_fixture(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1"},
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"
    return proc.stdout.strip()


def _init_git_fixture(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git_fixture(root, "init", "-q", "-b", "main")
    _git_fixture(root, "config", "user.email", "fixture@example.invalid")
    _git_fixture(root, "config", "user.name", "pipeline fixture")


def _real_bundle_fixture(tmp_path: Path) -> tuple[Path, Path, str, str]:
    code, mem = tmp_path / "code", tmp_path / "memory"
    _init_git_fixture(code)
    _init_git_fixture(mem)
    (code / "pkg").mkdir()
    (code / "pkg" / "gate.py").write_text(
        "def check_gate(x):\n    return x > 0\n\n\ndef gone_helper():\n    return 1\n",
        encoding="utf-8",
    )
    _git_fixture(code, "add", "-A")
    _git_fixture(code, "commit", "-q", "-m", "base code")
    code_base = _git_fixture(code, "rev-parse", "HEAD")

    tree = _git_fixture(code, "rev-parse", f"{code_base}^{{tree}}")
    trees = CodeTrees.open(code, tree, tree)
    blob = trees.base()["pkg/gate.py"]
    rlz_loc = {"kind": "symbol", "name": "check_gate"}
    ref_loc = {"kind": "symbol", "name": "gone_helper"}
    rlz_res = trees.resolve("pkg/gate.py", rlz_loc, blob, blob)
    ref_res = trees.resolve("pkg/gate.py", ref_loc, blob, blob)
    assert rlz_res is not None and ref_res is not None

    origin = {"task": "261210-GCP-L1"}
    files = {
        "knowledge/layout.json": canonical_text(
            {"schema": "ar-memory-layout/v2", "conversion": "1"}
        ),
        "knowledge/invariants/INV-AAAAAA-rule.json": canonical_text(
            {
                "schema": "ar-invariant/v1",
                "id": "INV-AAAAAA",
                "revision": 1,
                "status": "accepted",
                "statement": "Gate checks require positive input.",
                "applicability": "Always.",
                "conditions": ["x is an integer"],
                "exclusions": [],
                "supersedes": [],
                "admission": "legacy-unassessed",
                "origin": origin,
            }
        ),
        "knowledge/families/FAM-AAAAAA-group.json": canonical_text(
            {
                "schema": "ar-family/v1",
                "id": "FAM-AAAAAA",
                "revision": 1,
                "status": "accepted",
                "title": "Gate Family",
                "guarantee": "All gate invariants hold.",
                "members": ["INV-AAAAAA"],
                "routes": ["pkg"],
                "admission": "legacy-unassessed",
                "origin": origin,
            }
        ),
        "onboarding/pkg/gate.py.md": (
            "# gate.py\n\n## Role\n\nChecks gate [1].\n\n"
            "| Finding | Anchor | Source |\n| --- | --- | --- |\n"
            "| [1] | `gone_helper` | `pkg/gate.py` |\n"
        ),
        "onboarding/pkg/gate.py.json": canonical_text(
            {
                "schema": "ar-onboarding-file/v1",
                "path": "pkg/gate.py",
                "references": {
                    "1": {
                        "targets": [
                            {
                                "kind": "code",
                                "anchor": {
                                    "locator": ref_loc,
                                    "blob": blob,
                                    "content": ref_res.content,
                                },
                            }
                        ]
                    }
                },
                "realizes": [
                    {
                        "id": "RLZ-A00001",
                        "invariant": "INV-AAAAAA",
                        "role": "primary-authority",
                        "rationale": "Enforces positive gate.",
                        "anchor": {
                            "locator": rlz_loc,
                            "blob": blob,
                            "content": rlz_res.content,
                        },
                    }
                ],
            }
        ),
    }
    for rel, content in files.items():
        dst = mem / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    _git_fixture(mem, "add", "-A")
    _git_fixture(mem, "commit", "-q", "-m", f"base memory\n\nCode-Commit: {code_base}")
    mem_base = _git_fixture(mem, "rev-parse", "HEAD")

    # Mutate working tree: change check_gate (touches INV-AAAAAA) & remove gone_helper (stale ref).
    (code / "pkg" / "gate.py").write_text(
        "def check_gate(x):\n    return x >= 1\n",
        encoding="utf-8",
    )
    return code, mem, code_base, mem_base


INTEGRITY_LAYOUT = canonical_text({"schema": "ar-memory-layout/v2", "conversion": "1"})


def git_blob_oid(repo: Path, rev: str, path: str) -> str:
    return run_git(repo, ["rev-parse", f"{rev}:{path}"]).stdout.strip()


def write_text_files(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def _write_enclosure_task_docs(
    task_root: Path, leaf_id: str, slug: str, extra_tasks: list[dict[str, Any]] | None
) -> None:
    write_task_doc(
        task_root,
        TaskDocument.model_validate(
            {
                "id": "261112-BUG",
                "slug": "task",
                "title": "Bug Fixes",
                "kind": "master",
                "repo": "agents-remember",
                "type": "Master (Code)",
                "createdAt": "2027-01-01T00:00",
                "sections": [{"kind": "subTasks", "heading": "Sub-tasks"}],
            }
        ),
    )
    write_task_doc(
        task_root,
        TaskDocument.model_validate(
            {
                "id": leaf_id,
                "slug": slug,
                "title": "Bundle Integrity",
                "kind": "subTask",
                "repo": "agents-remember",
                "type": "Code",
                "status": "inProgress",
                "createdAt": "2027-01-01T00:00",
            }
        ),
    )
    for extra in extra_tasks or ():
        write_task_doc(task_root, TaskDocument.model_validate(extra))


def write_leaf_enclosure(
    tmp_path: Path,
    repos: tuple[Path, Path],
    bases: tuple[str, str],
    *,
    leaf_id: str = "261112-BUG-L120",
    extra_tasks: list[dict[str, Any]] | None = None,
) -> tuple[Path, PipelineConfig]:
    """Create a real converted leaf enclosure + worktrees and return ``(coord_root, cfg)``."""
    code, mem = repos
    code_base, mem_base = bases
    slug = "120_bundle_integrity"
    coord = tmp_path / "coord"
    settings_path = tmp_path / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps(
            {
                "coordinationRoot": str(coord),
                "workspaceRoot": str(tmp_path),
                "transcriptRoot": str(tmp_path / "transcripts"),
                "repositories": {"agents-remember": {"path": str(code), "memoryRoot": str(mem)}},
            }
        ),
        encoding="utf-8",
    )
    _write_enclosure_task_docs(
        coord / "tasks" / "agents-remember" / "261112_bug", leaf_id, slug, extra_tasks
    )
    ctask = ContractTask(
        coordination_root=coord,
        repo_name="agents-remember",
        name="261112_bug",
        workflow_kind="light-task",
        memory_mode="external",
    )
    contract = default_contract(
        ctask,
        leaf=LeafIdentity(worktree_name=slug, leaf_id=leaf_id, lifecycle_id="lc-120"),
        code=RepoBranchPlan(
            repo_path=code, source_branch="main", work_branch=f"ar/{slug}", base_commit=code_base
        ),
        memory=RepoBranchPlan(
            repo_path=mem,
            source_branch="main",
            work_branch=f"ar/memory-{slug}",
            base_commit=mem_base,
        ),
    )
    for repo_dir in (code, mem):
        _git_fixture(repo_dir, "update-ref", "refs/remotes/origin/main", "HEAD")
        _git_fixture(
            repo_dir, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"
        )
        _git_fixture(repo_dir, "config", "agents-remember.defaultBranch", "main")
    assert contract.memory_worktree is not None
    contract.code_worktree.parent.mkdir(parents=True, exist_ok=True)
    _git_fixture(
        code, "worktree", "add", "-q", "-b", f"ar/{slug}", str(contract.code_worktree), "HEAD"
    )
    _git_fixture(
        mem,
        "worktree",
        "add",
        "-q",
        "-b",
        f"ar/memory-{slug}",
        str(contract.memory_worktree),
        "HEAD",
    )
    contract.contract_path.parent.mkdir(parents=True, exist_ok=True)
    write_contract(contract.contract_path, contract)
    cfg = replace(
        _make_cfg(tmp_path / "run"),
        contract_path=contract.contract_path,
        config_path=settings_path,
        code_root=contract.code_worktree,
        memory_root=contract.memory_worktree,
    )
    return coord, replace(cfg, ar=replace(cfg.ar, coordination_root=coord))
