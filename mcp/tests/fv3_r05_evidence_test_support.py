"""Shared six-status paired code/memory fixture for shared formal evidence tests.

Builds a real paired Git code and converted v2 memory repository with invariants, a family,
accepted/disputed/retired assumptions, passing/chain/failed/retired proof packages, formal claims
(verified, partial, stale via disputed assumption, downstream chain stale, failed, bound
exception, unverified with PRF-* test proof, unrelated isolated file, and retired), and a leaf
series contract.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.application.knowledge_currentness import CodeTree
from agents_remember.application.knowledge_reader.selection import (
    ReaderSelection,
    selection_for_dataset,
)
from agents_remember.application.published_intent import select_knowledge_dataset
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.memory_quality.verification.manifest import load_toolchain_manifest
from agents_remember.models.knowledge_files import canonical_text, record_path
from agents_remember.models.knowledge_files.assumptions import (
    assertion_targets_from_links,
    compute_assertion_digest,
)
from agents_remember.models.knowledge_files.documents import file_sidecar_path
from agents_remember.models.knowledge_files.formal import (
    formal_bytes_sha256,
    formal_declaration_digest,
)
from agents_remember.models.knowledge_files.records import AssumptionRecord
from agents_remember.models.verification.manifest import formal_source_closure_sha256

__all__ = [
    "FormalFixture",
    "build_fixture",
    "open_selection",
]

_ORIGIN: dict[str, Any] = {"task": "261222-FV3", "leaf": "261222-FV3-L5"}
_MANIFEST = load_toolchain_manifest()
_RES_ID = _MANIFEST.resolutionId
_KERNEL_SHA = formal_bytes_sha256(b"fv3-r05-kernel-v1")
_EMIT_OK = formal_bytes_sha256(b"fv3-r05-emit-ok")
_EMIT_FAIL = formal_bytes_sha256(b"fv3-r05-emit-fail")
_EMIT_CHAIN = formal_bytes_sha256(b"fv3-r05-emit-chain")
_DECL_VERIFIED = formal_declaration_digest("ok/thm_verified", "Nat -> Nat")
_DECL_PARTIAL = formal_declaration_digest("ok/thm_partial", "Nat -> Nat")
_DECL_UPSTREAM = formal_declaration_digest("chain/thm_up", "Nat -> Nat")
_DECL_DOWNSTREAM = formal_declaration_digest("chain/thm_down", "Nat -> Nat")
_DECL_FAILED = formal_declaration_digest("fail/thm_fail", "Nat -> Nat")
_DECL_EXCEPTION = formal_declaration_digest("ok/thm_exc", "Nat -> Nat")
_DECL_UNRELATED = formal_declaration_digest("ok/thm_unrelated", "Nat -> Nat")

_GIT_ENV = {
    "PATH": "/usr/bin:/bin:/usr/local/bin",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}

_SRC_OK = "knowledge/formal-sources/ok/main.bend"
_SRC_CHAIN = "knowledge/formal-sources/chain/main.bend"
_SRC_FAIL = "knowledge/formal-sources/fail/main.bend"


@dataclass(frozen=True)
class _AsmSpec:
    slug: str
    asm_id: str
    proposition: str
    links: tuple[dict[str, Any], ...] = ()
    stance: str | None = None
    reason: str | None = None
    status: str | None = None


@dataclass(frozen=True)
class _PkgSpec:
    slug: str
    pkg_id: str
    src_rel: str
    src_sha: str
    emitted_sha: str
    decls: tuple[tuple[str, str, str], ...]
    outcome: str = "passed"
    negative_control: bool = True
    status: str | None = None


@dataclass(frozen=True)
class _ClaimSpec:
    slug: str
    claim_id: str
    pkg_id: str
    decl_name: str
    decl_digest: str
    target_id: str
    code_scope: tuple[str, ...]
    assumptions: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    uncovered: tuple[str, ...] = ()
    exception: dict[str, Any] | None = None
    status: str | None = None
    title: str | None = None


@dataclass(frozen=True)
class _SidecarSpec:
    code_path: str
    inv_id: str
    entry_id: str
    proof_entry_id: str | None = None


@dataclass(frozen=True)
class FormalFixture:
    """Paired code/memory Git fixture and runtime config for formal evidence tests."""

    root: Path
    code: Path
    memory: Path
    coord: Path
    contract: Path
    repos: dict[str, RepositoryScope]
    config: McpRuntimeConfig
    code_base: str
    memory_base: str


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env={**_GIT_ENV, "HOME": str(repo)},
    )
    return completed.stdout.strip()


def _init_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")


def _commit_all(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _write_json(root: Path, rel: str, doc: dict[str, Any]) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(canonical_text(doc), encoding="utf-8")


def _write_bytes(root: Path, rel: str, raw: bytes) -> str:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    return formal_bytes_sha256(raw)


def _invariant_doc(inv_id: str, statement: str, *, status: str | None = None) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": "ar-invariant/v1",
        "id": inv_id,
        "revision": 1,
        "title": f"Rule {inv_id}",
        "statement": statement,
        "applicability": "Applies across formal evidence readers.",
        "conditions": [],
        "exclusions": [],
        "supersedes": [],
        "admission": "legacy-unassessed",
        "origin": _ORIGIN,
    }
    if status is not None:
        doc["status"] = status
    return doc


def _family_doc(fam_id: str, title: str, members: list[str], routes: list[str]) -> dict[str, Any]:
    return {
        "schema": "ar-family/v1",
        "id": fam_id,
        "revision": 1,
        "title": title,
        "guarantee": f"Joint guarantee for {title}.",
        "members": members,
        "routes": routes,
        "admission": "legacy-unassessed",
        "origin": _ORIGIN,
    }


def _assumption_doc(spec: _AsmSpec) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": "ar-assumption/v1",
        "id": spec.asm_id,
        "revision": 1,
        "proposition": spec.proposition,
        "basis": "Fixture basis for formal evidence verification.",
        "links": list(spec.links),
        "origin": _ORIGIN,
    }
    if spec.status is not None:
        doc["status"] = spec.status
    parsed = AssumptionRecord.model_validate(doc)
    digest = compute_assertion_digest(
        parsed.proposition, parsed.basis, assertion_targets_from_links(parsed.links)
    )
    doc["attributions"] = [
        {
            "role": "worker",
            "task": "261222-FV3",
            "summary": "Declared in formal evidence fixture.",
            "assertionDigest": digest,
        }
    ]
    if spec.stance is not None:
        doc["assessments"] = [
            {
                "role": "reviewer",
                "task": "261222-FV3",
                "stance": spec.stance,
                "reason": spec.reason or f"Reviewer marked assumption {spec.stance}.",
                "assessedAssertionDigest": digest,
                "round": 1,
            }
        ]
    return doc


def _package_doc(spec: _PkgSpec) -> dict[str, Any]:
    closure = formal_source_closure_sha256(spec.src_rel, [(spec.src_rel, spec.src_sha)])
    doc: dict[str, Any] = {
        "schema": "ar-proof-package/v1",
        "id": spec.pkg_id,
        "revision": 1,
        "title": f"Proof package {spec.pkg_id}",
        "engine": "bend2",
        "toolchainResolutionId": _RES_ID,
        "entrypoint": spec.src_rel,
        "sourceFiles": [{"path": spec.src_rel, "sha256": spec.src_sha}],
        "latestRun": {
            "outcome": spec.outcome,
            "executedAt": "2026-12-22T12:00:00+00:00",
            "resolutionId": _RES_ID,
            "sourceClosureSha256": closure,
            "emittedBendttSha256": spec.emitted_sha,
            "kernelBinarySha256": _KERNEL_SHA,
            "negativeControlPassed": spec.negative_control,
            "runnerRole": "curator",
            "checkedDeclarations": [
                {"name": name, "emittedName": emitted, "declarationDigest": digest}
                for name, emitted, digest in spec.decls
            ],
        },
        "origin": _ORIGIN,
    }
    if spec.status is not None:
        doc["status"] = spec.status
    return doc


def _claim_doc(spec: _ClaimSpec) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": "ar-formal-claim/v1",
        "id": spec.claim_id,
        "revision": 1,
        "title": spec.title or f"Formal claim {spec.claim_id}",
        "packageId": spec.pkg_id,
        "declarationName": spec.decl_name,
        "declarationDigest": spec.decl_digest,
        "covers": {
            "targetId": spec.target_id,
            "targetRevision": 1,
            "clauseSummary": f"Formally covers {spec.target_id} with deterministic proof witness.",
            "uncoveredClauses": list(spec.uncovered),
        },
        "assumptions": list(spec.assumptions),
        "codeScope": list(spec.code_scope),
        "dependsOnClaims": list(spec.depends_on),
        "origin": _ORIGIN,
    }
    if spec.exception is not None:
        doc["exception"] = spec.exception
    if spec.status is not None:
        doc["status"] = spec.status
    return doc


def _write_sidecar(memory: Path, code: Path, spec: _SidecarSpec) -> None:
    blob = _git(code, "rev-parse", f"HEAD:{spec.code_path}")
    raw = (code / spec.code_path).read_bytes()
    content_sha = formal_bytes_sha256(raw)
    doc: dict[str, Any] = {
        "schema": "ar-onboarding-file/v1",
        "path": spec.code_path,
        "references": {},
        "realizes": [
            {
                "id": spec.entry_id,
                "invariant": spec.inv_id,
                "anchor": {"locator": {"kind": "file"}, "blob": blob, "content": content_sha},
                "role": "primary-authority",
                "rationale": f"Realizes {spec.inv_id}.",
            }
        ],
    }
    if spec.proof_entry_id is not None:
        doc["proves"] = [
            {
                "id": spec.proof_entry_id,
                "invariant": spec.inv_id,
                "anchor": {"locator": {"kind": "file"}, "blob": blob, "content": content_sha},
                "facet": f"Unit test verifies {spec.inv_id}.",
            }
        ]
    _write_json(memory, file_sidecar_path(spec.code_path), doc)
    (memory / f"onboarding/{spec.code_path}.md").write_text(
        f"# {spec.code_path}\n", encoding="utf-8"
    )


def _write_leaf_contract(
    coord: Path,
    code: Path,
    memory: Path,
    *,
    code_base: str,
    memory_base: str,
) -> Path:
    task_root = coord / "tasks" / "demo" / "261222_fv3-r05"
    enclosure = task_root / "enclosures" / "261222-fv3-l5"
    enclosure.mkdir(parents=True, exist_ok=True)
    task_md = task_root / "05_leaf.md"
    task_md.write_text("# Leaf 05\n", encoding="utf-8")
    contract = enclosure / "series-contract.md"
    contract.write_text(
        "---\n"
        "schema: ar-series-contract/v1\n"
        "schemaVersion: 1.0\n"
        "kind: leaf\n"
        "task_id: 261222-FV3\n"
        "task_name: 261222_fv3-r05\n"
        "repo_name: demo\n"
        "workflow_kind: light-task\n"
        "memory_mode: external\n"
        "coordination:\n"
        f"  root: {coord}\n"
        f"  task_root: {task_root}\n"
        f"  task_artifact: {task_md}\n"
        f"  worktree_group: {code.parent}\n"
        "  leaf_id: 261222-FV3-L5\n"
        "code:\n"
        f"  repo_path: {code}\n"
        "  source_branch: main\n"
        "  work_branch: leaf\n"
        f"  base_commit: {code_base}\n"
        f"  worktree: {code}\n"
        "memory:\n"
        "  mode: external\n"
        f"  repo_path: {memory}\n"
        "  source_branch: main\n"
        "  work_branch: leaf\n"
        f"  base_commit: {memory_base}\n"
        f"  worktree: {memory}\n"
        f"  ledger: {memory / 'memory.md'}\n"
        "human_review:\n"
        "  status: pending-review\n"
        "  approved_for_commit: no\n"
        "closeout:\n"
        "  status: not-started\n"
        "integration:\n"
        "  status: not-started\n"
        "  cleanup: pending\n"
        "---\n",
        encoding="utf-8",
    )
    return contract


def _write_code_repo(code: Path) -> tuple[str, str]:
    _init_repo(code)
    code_files = {
        "src/verified.py": "def verified_guard() -> bool:\n    return True\n",
        "src/partial.py": "def partial_guard() -> bool:\n    return True\n",
        "src/chain.py": "def chain_guard() -> bool:\n    return True\n",
        "src/failed.py": "def failed_guard() -> bool:\n    return False\n",
        "src/exception.py": "def exception_guard() -> bool:\n    return True\n",
        "src/unverified.py": "def unverified_guard() -> bool:\n    return True\n",
        "src/nosidecar.py": "def unindexed_guard() -> bool:\n    return True\n",
        "other/unrelated.py": "def unrelated_guard() -> bool:\n    return True\n",
    }
    for rel, text in code_files.items():
        path = code / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    code_base = _commit_all(code, "initial code")
    exc_blob = _git(code, "rev-parse", "HEAD:src/exception.py")
    return code_base, exc_blob


def _write_guarantees_and_sidecars(memory: Path, code: Path) -> None:
    invs = (
        ("INV-FV0501", "Verified guarantee holds with full formal proof."),
        ("INV-FV0502", "Partial guarantee leaves rollback timeout clause uncovered."),
        ("INV-FV0503", "Upstream guarantee depends on a disputed runtime assumption."),
        ("INV-FV0505", "Failed guarantee whose proof package failed negative control."),
        ("INV-FV0506", "Exception guarantee authorized by developer with bound blob."),
        ("INV-FV0507", "Unverified guarantee covered only by unit test PRF entry."),
        ("INV-FV0508", "Unrelated guarantee in separate folder for narrow impact checks."),
    )
    for inv_id, statement in invs:
        _write_json(
            memory,
            record_path("invariant", inv_id, inv_id.lower()),
            _invariant_doc(inv_id, statement),
        )
    _write_json(
        memory,
        record_path("family", "FAM-FV0501", "formal-chain-family"),
        _family_doc("FAM-FV0501", "Formal chain family", ["INV-FV0503"], ["src"]),
    )
    for sc_spec in (
        _SidecarSpec("src/verified.py", "INV-FV0501", "RLZ-FV0501"),
        _SidecarSpec("src/partial.py", "INV-FV0502", "RLZ-FV0502"),
        _SidecarSpec("src/chain.py", "INV-FV0503", "RLZ-FV0503"),
        _SidecarSpec("src/failed.py", "INV-FV0505", "RLZ-FV0505"),
        _SidecarSpec("src/exception.py", "INV-FV0506", "RLZ-FV0506"),
        _SidecarSpec("src/unverified.py", "INV-FV0507", "RLZ-FV0507", proof_entry_id="PRF-FV0507"),
        _SidecarSpec("other/unrelated.py", "INV-FV0508", "RLZ-FV0508"),
    ):
        _write_sidecar(memory, code, sc_spec)


def _write_assumptions_and_packages(memory: Path) -> None:
    src_ok_sha = _write_bytes(memory, _SRC_OK, b"def thm_verified : Nat -> Nat = lambda x. x\n")
    src_chain_sha = _write_bytes(memory, _SRC_CHAIN, b"def thm_up : Nat -> Nat = lambda x. x\n")
    src_fail_sha = _write_bytes(memory, _SRC_FAIL, b"def thm_fail : Nat -> Nat = lambda x. x\n")

    for asm_spec in (
        _AsmSpec(
            "disputed-clock",
            "ASM-FV0501",
            "Monotonic lattice clock never rewinds under formal evidence sync.",
            links=({"relation": "underlies", "target": "route:src"},),
            stance="disputed",
            reason="Host NTP step can rewind wall clock.",
        ),
        _AsmSpec(
            "accepted-bound",
            "ASM-FV0502",
            "Bounded packet size fits within single transport frame.",
            links=({"relation": "underlies", "target": "route:src/nosidecar.py"},),
            stance="accepted",
            reason="Checked against protocol framing.",
        ),
        _AsmSpec(
            "retired-premise",
            "ASM-FV0599",
            "Retired obsidian formal assumption should stay invisible in live search.",
            status="retired",
        ),
    ):
        _write_json(
            memory,
            record_path("assumption", asm_spec.asm_id, asm_spec.slug),
            _assumption_doc(asm_spec),
        )

    for pkg_spec in (
        _PkgSpec(
            "ok-pkg",
            "PPK-FV0501",
            _SRC_OK,
            src_ok_sha,
            _EMIT_OK,
            (
                ("thm_verified", "ok/thm_verified", _DECL_VERIFIED),
                ("thm_partial", "ok/thm_partial", _DECL_PARTIAL),
                ("thm_exc", "ok/thm_exc", _DECL_EXCEPTION),
                ("thm_unrelated", "ok/thm_unrelated", _DECL_UNRELATED),
            ),
        ),
        _PkgSpec(
            "chain-pkg",
            "PPK-FV0502",
            _SRC_CHAIN,
            src_chain_sha,
            _EMIT_CHAIN,
            (
                ("thm_up", "chain/thm_up", _DECL_UPSTREAM),
                ("thm_down", "chain/thm_down", _DECL_DOWNSTREAM),
            ),
        ),
        _PkgSpec(
            "fail-pkg",
            "PPK-FV0503",
            _SRC_FAIL,
            src_fail_sha,
            _EMIT_FAIL,
            (("thm_fail", "fail/thm_fail", _DECL_FAILED),),
            outcome="failed",
            negative_control=False,
        ),
        _PkgSpec(
            "retired-pkg",
            "PPK-FV0599",
            _SRC_OK,
            src_ok_sha,
            _EMIT_OK,
            (("thm_verified", "ok/thm_verified", _DECL_VERIFIED),),
            status="retired",
        ),
    ):
        _write_json(
            memory,
            record_path("proof_package", pkg_spec.pkg_id, pkg_spec.slug),
            _package_doc(pkg_spec),
        )


def _write_claims(memory: Path, exc_blob: str) -> None:
    for cl_spec in (
        _ClaimSpec(
            "verified-claim",
            "FCL-FV0501",
            "PPK-FV0501",
            "thm_verified",
            _DECL_VERIFIED,
            "INV-FV0501",
            ("src/verified.py", "src/nosidecar.py"),
            assumptions=("ASM-FV0502",),
            title="Obsidian verified formal claim",
        ),
        _ClaimSpec(
            "partial-claim",
            "FCL-FV0502",
            "PPK-FV0501",
            "thm_partial",
            _DECL_PARTIAL,
            "INV-FV0502",
            ("src/partial.py",),
            uncovered=("rollback timeout recovery path",),
        ),
        _ClaimSpec(
            "upstream-disputed-claim",
            "FCL-FV0503",
            "PPK-FV0502",
            "thm_up",
            _DECL_UPSTREAM,
            "INV-FV0503",
            ("src/chain.py",),
            assumptions=("ASM-FV0501",),
        ),
        _ClaimSpec(
            "downstream-family-claim",
            "FCL-FV0504",
            "PPK-FV0502",
            "thm_down",
            _DECL_DOWNSTREAM,
            "FAM-FV0501",
            ("src/chain.py",),
            depends_on=("FCL-FV0503",),
        ),
        _ClaimSpec(
            "failed-claim",
            "FCL-FV0505",
            "PPK-FV0503",
            "thm_fail",
            _DECL_FAILED,
            "INV-FV0505",
            ("src/failed.py",),
        ),
        _ClaimSpec(
            "exception-claim",
            "FCL-FV0506",
            "PPK-FV0501",
            "thm_exc",
            _DECL_EXCEPTION,
            "INV-FV0506",
            ("src/exception.py",),
            assumptions=("ASM-FV0502",),
            exception={
                "authorizer": "developer",
                "task": "261222-FV3",
                "reason": "Deferred proof replay approved for legacy boundary.",
                "boundTargetRevision": 1,
                "boundCodeScopeBlobs": {"src/exception.py": exc_blob},
                "boundAssumptionRevisions": {"ASM-FV0502": 1},
                "recordedAt": "2026-12-22T12:05:00+00:00",
            },
        ),
        _ClaimSpec(
            "unrelated-claim",
            "FCL-FV0508",
            "PPK-FV0501",
            "thm_unrelated",
            _DECL_UNRELATED,
            "INV-FV0508",
            ("other/unrelated.py",),
        ),
        _ClaimSpec(
            "retired-claim",
            "FCL-FV0599",
            "PPK-FV0501",
            "thm_verified",
            _DECL_VERIFIED,
            "INV-FV0501",
            ("src/verified.py",),
            status="retired",
            title="Retired obsidian formal claim",
        ),
    ):
        _write_json(
            memory,
            record_path("formal_claim", cl_spec.claim_id, cl_spec.slug),
            _claim_doc(cl_spec),
        )


def build_fixture(tmp_path: Path) -> FormalFixture:
    """Create a paired code + converted memory fixture covering all formal evidence states."""

    code = tmp_path / "code"
    memory = tmp_path / "memory"
    coord = tmp_path / "coord"
    code_base, exc_blob = _write_code_repo(code)

    _init_repo(memory)
    _write_json(
        memory, "knowledge/layout.json", {"schema": "ar-memory-layout/v2", "conversion": "v2"}
    )
    (memory / "memory.md").write_text("# Memory\n", encoding="utf-8")
    _write_guarantees_and_sidecars(memory, code)
    _write_assumptions_and_packages(memory)
    _write_claims(memory, exc_blob)
    memory_base = _commit_all(memory, "initial formal memory")

    contract = _write_leaf_contract(
        coord, code, memory, code_base=code_base, memory_base=memory_base
    )
    repos = {"demo": RepositoryScope(repo_id="demo", path=code, memory_root=memory)}
    config = McpRuntimeConfig(
        config_path=tmp_path / "settings.json",
        workspace_root=tmp_path,
        coordination_root=coord,
        transcript_root=tmp_path / "transcripts",
        repositories=repos,
    )
    return FormalFixture(
        root=tmp_path,
        code=code,
        memory=memory,
        coord=coord,
        contract=contract,
        repos=repos,
        config=config,
        code_base=code_base,
        memory_base=memory_base,
    )


def open_selection(fix: FormalFixture) -> ReaderSelection:
    """Open a :class:`ReaderSelection` paired to ``fix.code`` HEAD tree."""

    selected = select_knowledge_dataset(fix.memory, coordination_root=fix.coord)
    assert selected.memory_tree is not None
    tree_id = _git(fix.code, "rev-parse", "HEAD^{tree}")
    return selection_for_dataset(
        repository_id="demo",
        memory_root=fix.memory,
        database_path=selected.database_path,
        tree_key=selected.memory_tree.tree_key,
        code_tree=CodeTree(fix.code, tree_id),
        coordination_root=fix.coord,
    )
