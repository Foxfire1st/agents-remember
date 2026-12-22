"""The ``knowledge_read(view="curation_bundle")`` view and the CLI's shared bundle route.

One call reads the leaf contract (or four explicit sides), captures the code worktree without
writing a loose object, captures the memory worktree, runs the worklist once, and publishes the
content-addressed JSON/Markdown pair. Every side is read through the existing worklist owners:

* **C** is captured with :func:`~agents_remember.application.worktree_code_state.capture_worktree`
  into scratch storage and passed to ``CodeTrees.open(..., object_inputs=...)`` -- never
  ``worktree_candidate_tree`` -- so the repository's ``.git/objects`` is untouched.
* **K_B** is the contract's recorded memory base (ancestry verified by
  :func:`~agents_remember.application.knowledge_worklist.recorded_base.recorded_memory_base`);
  an unconverted K_B is converted with ``cache_directory=None``, so ``<coord>/runtime/`` stays
  untouched as well.
* **K_C** is the memory worktree's captured directory.
* **No index** is selected or built: this view reads no derived SQLite index, which is why it is
  dispatched before ``_select`` in the mounted reader.
"""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final

from agents_remember.application.knowledge_curation_bundle.builder import (
    DEFAULT_CONTEXT_LINES,
    DEFAULT_MAX_BUNDLE_BYTES,
    DEFAULT_MAX_HUNK_BYTES,
    BuiltBundle,
    BundleInputs,
    build_curation_bundle,
    build_incomplete_bundle,
)
from agents_remember.application.knowledge_curation_bundle.obligations import (
    ObligationContext,
    obligation_mcp_summary,
)
from agents_remember.application.knowledge_curation_bundle.render_md import (
    TARGET_SINGLE_READ_MD_BYTES,
    formatted_read_bytes,
)
from agents_remember.application.knowledge_reports import (
    ReportWriteError,
    resolve_reports_dir,
    write_report_pair,
)
from agents_remember.application.knowledge_worklist.base_cache import converted_base_files
from agents_remember.application.knowledge_worklist.code import CodeReadError, CodeTrees
from agents_remember.application.knowledge_worklist.compute import (
    Incomplete,
    WorklistInputs,
    WorklistRun,
    compute_worklist_run,
    incomplete_worklist,
)
from agents_remember.application.knowledge_worklist.consolidation import Listing
from agents_remember.application.knowledge_worklist.knowledge import (
    KnowledgeSide,
    KnowledgeSideUnreadable,
)
from agents_remember.application.knowledge_worklist.leaf import (
    leaf_consolidation_list,
    leaf_expected_effects,
    leaf_maintenance_scope,
)
from agents_remember.application.knowledge_worklist.leaf_completion import settled_unexplained
from agents_remember.application.knowledge_worklist.onboarding_trace import (
    PreloadedTraceFiles,
    TraceSideRequest,
    worklist_onboarding,
)
from agents_remember.application.knowledge_worklist.planned_effects import Declaration
from agents_remember.application.knowledge_worklist.recorded_base import (
    RecordedMemoryBaseError,
    recorded_memory_base,
)
from agents_remember.application.knowledge_worklist.unexplained import (
    CoverageUnreadable,
    RouteCoverage,
    route_coverage,
)
from agents_remember.application.worktree_code_state import (
    WorktreeCapture,
    WorktreeCaptureError,
    capture_worktree,
)
from agents_remember.kernel.atomic_write import atomic_write_bytes
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git,
)
from agents_remember.memory.conversion.base import pinned_version
from agents_remember.memory.knowledge_index import (
    MemoryTreeError,
    MemoryTreeSnapshot,
    directory_snapshot,
    git_tree_snapshot,
)
from agents_remember.memory_quality.knowledge_validator.trees import KnowledgeTree
from agents_remember.models.knowledge_files.documents import KNOWLEDGE_ROOT
from agents_remember.tasks.leaf_decisions import LeafDocumentUnresolved
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

__all__ = [
    "BUNDLE_VIEW",
    "REPORT_STEM",
    "BundleIncomplete",
    "BundleRefusal",
    "BundleRequest",
    "build_for_request",
    "run_curation_bundle_view",
    "write_bundle_pair",
]

BUNDLE_VIEW: Final = "curation_bundle"
REPORT_STEM: Final = "knowledge-curation-bundle"
_CENSUS_PREFIX: Final = f"{KNOWLEDGE_ROOT}/census/"
_READ_ON: Final = (
    "open the Markdown bundle for the grouped obligations and exact hunks; "
    "the JSON holds the full catalogs and every record"
)


class BundleRefusal(Exception):
    """The request itself cannot be served: a refusal code and its sentence."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


class BundleIncomplete(Exception):
    """A comparison input that cannot be read: which one, and why."""

    def __init__(self, input_name: str, detail: str) -> None:
        super().__init__(detail)
        self.input = input_name
        self.detail = detail


@dataclass(frozen=True)
class BundleRequest:
    """Everything one bundle call names: a leaf contract, or the four explicit sides."""

    contract_path: Path | None = None
    code_repository: Path | None = None
    base: str | None = None
    candidate: str | None = None
    code_worktree: Path | None = None
    memory_repository: Path | None = None
    memory_base: str | None = None
    memory_candidate: str | Path | None = None
    memory_worktree: Path | None = None
    owner: str | None = None
    maintenance_scope: bool = False
    coordination_root: Path | None = None
    context_lines: int = DEFAULT_CONTEXT_LINES
    max_hunk_bytes: int = DEFAULT_MAX_HUNK_BYTES
    max_bundle_bytes: int = DEFAULT_MAX_BUNDLE_BYTES


@dataclass
class _Sides:
    """The resolved four sides plus the facts a bundle's ``gitMeta`` always names."""

    code: CodeTrees
    base: KnowledgeSide
    candidate: KnowledgeSide
    pairing: dict[str, Any]
    coverage: RouteCoverage
    meta: dict[str, Any]
    memory_root: str | None
    owner: str | None
    contract_path: Path | None
    capture: WorktreeCapture | None = None
    contract: WorktreeContract | None = None
    expected_effects: tuple[Declaration, ...] | None = None
    maintenance_scope: bool = False
    consolidation: Listing | None = None
    memory_repository: Path | None = None
    memory_base: str | None = None
    converted_base: bool = False

    def close(self) -> None:
        if self.capture is not None:
            self.capture.close()
            self.capture = None


def build_for_request(request: BundleRequest) -> tuple[BuiltBundle, dict[str, Any]]:
    """Resolve the sides, run the worklist once, and build the bundle; close the capture.

    A request that names no usable contract is refused (:class:`BundleRefusal`); an input the
    comparison cannot read answers the one explicit ``incomplete`` bundle instead
    (:class:`BundleIncomplete` never escapes this function).
    """

    try:
        sides = _resolve(request)
    except BundleIncomplete as missing:
        meta = {"owner": request.owner}
        return build_incomplete_bundle(meta, [(missing.input, missing.detail)]), meta
    try:
        worklist = compute_worklist_run(
            WorklistInputs(
                code=sides.code,
                base=sides.base,
                candidate=sides.candidate,
                pairing=sides.pairing,
                maintenance_scope=(
                    sides.maintenance_scope
                    if sides.contract is not None
                    else request.maintenance_scope
                ),
                owner=sides.owner,
                expected_effects=sides.expected_effects,
                coverage=sides.coverage,
                coordination_root=(
                    sides.contract.coordination_root
                    if sides.contract is not None
                    else request.coordination_root
                ),
                consolidation=sides.consolidation,
            )
        )
        if sides.contract is not None:
            worklist = _leaf_completed(worklist, sides)
        meta = {
            **sides.meta,
            "worklistDigest": worklist.document.get("digest"),
            **_persisted_worklist(sides.contract_path, worklist.document.get("digest")),
        }
        obligation_ctx = ObligationContext(
            owner=sides.owner,
            coordination_root=(
                sides.contract.coordination_root
                if sides.contract is not None
                else request.coordination_root
            ),
            repo_name=sides.contract.repo_name if sides.contract is not None else None,
            base_code_commit=str(sides.meta["baseCommit"]),
            memory_repository=sides.memory_repository or Path("."),
            memory_tree=str(sides.meta["memoryCandidateTree"]),
        )
        built = build_curation_bundle(
            BundleInputs(
                code=sides.code,
                run=worklist,
                base=sides.base,
                candidate=sides.candidate,
                git_meta=meta,
                context_lines=request.context_lines,
                max_hunk_bytes=request.max_hunk_bytes,
                max_bundle_bytes=request.max_bundle_bytes,
                obligations_context=obligation_ctx,
                memory_worktree=(
                    sides.contract.memory_worktree
                    if sides.contract is not None
                    else request.memory_worktree
                ),
            )
        )
    finally:
        sides.close()
    return built, meta


def _leaf_completed(run: WorklistRun, sides: _Sides) -> WorklistRun:
    """The leaf's full worklist: MIK-R30's onboarding items and MIK-R10's settling.

    ``leaf_worklist`` composes these over the same sides; a bundle that stopped at
    ``compute_worklist_run`` would report a different ``worklistDigest`` and could call a
    persisted worklist *stale*. The code blobs are read from the run's own candidate tree
    through the capture's object store, and the converted-base cache stays ``None``, so the
    composition writes nothing.
    """

    contract = sides.contract
    assert contract is not None and contract.memory_worktree is not None
    document = run.document
    if document.get("state") == "complete":
        try:
            code_blobs = _leaf_code_blobs(sides, document)
        except (CodeReadError, subprocess.SubprocessError) as error:
            document = incomplete_worklist(
                Incomplete("C", f"the code candidate's blobs cannot be read: {error}"),
                owner=document.get("owner"),
                pairing=document.get("pairing"),
            )
        else:
            request = TraceSideRequest(
                owner=str(document.get("owner") or contract.leaf_id or contract.task_name),
                memory_repository=sides.memory_repository or contract.memory_worktree,
                memory_base=sides.memory_base or contract.memory_base_commit,
                memory_candidate=contract.memory_worktree,
                code_repository=sides.code.repository,
                code_base=str(sides.meta["baseCommit"]),
                cache_directory=None,
            )
            document = worklist_onboarding(
                document,
                contract,
                request,
                code_blobs=code_blobs,
                preloaded=PreloadedTraceFiles(
                    base_files=sides.base.files,
                    candidate_files=sides.candidate.files,
                    converted_base=sides.converted_base,
                ),
            )
    return WorklistRun(document=settled_unexplained(document), hunks=run.hunks)


def _leaf_code_blobs(sides: _Sides, document: Mapping[str, Any]) -> dict[str, str | None]:
    """Each changed source file's blob at C, read through the bundle's own code trees."""

    pairing = document.get("pairing") or {}
    tree = (pairing.get("candidate") or {}).get("tree")
    if not isinstance(tree, str) or not tree:
        raise CodeReadError("the worklist names no code candidate tree")
    blobs = sides.code.objects.tree(tree)
    return {
        str(change["path"]): blobs.get(str(change["path"]))
        for change in document.get("changes", [])
        if isinstance(change, Mapping) and isinstance(change.get("path"), str)
    }


def run_curation_bundle_view(
    request: BundleRequest,
    *,
    config: Any | None = None,
    coordination_root: str | None = None,
    repository_id: str = "",
    directory: Path | None = None,
) -> dict[str, Any]:
    """One mounted ``curation_bundle`` answer: the pair on disk and its bounded summary."""

    try:
        built, _ = build_for_request(request)
    except BundleRefusal as refusal:
        return _refused(repository_id, refusal.code, refusal.detail)
    target = directory or resolve_reports_dir(
        config, REPORT_STEM, coordination_root=coordination_root
    )
    if target is None:
        return _refused(
            repository_id,
            "report-unwritable",
            "the report pair cannot be written: no log folder is known for this caller",
        )
    try:
        pair = write_report_pair(
            target,
            REPORT_STEM,
            built.digest,
            built.json_bytes,
            built.markdown_bytes,
            config=config,
        )
    except ReportWriteError as error:
        return _refused(repository_id, "report-unwritable", _write_detail(error))
    return _answer(built, pair.report, pair.markdown_report, request, repository_id)


def write_bundle_pair(directory: Path, built: BuiltBundle) -> tuple[Path, Path]:
    """Write the CLI's explicit ``--bundle-dir`` pair under its fixed names."""

    directory.mkdir(parents=True, exist_ok=True)
    report = directory / "curation-bundle.json"
    markdown_report = directory / "curation-bundle.md"
    atomic_write_bytes(report, built.json_bytes)
    atomic_write_bytes(markdown_report, built.markdown_bytes)
    return report, markdown_report


def _write_detail(error: ReportWriteError) -> str:
    return error.reason


def _refused(repository_id: str, code: str, detail: str) -> dict[str, Any]:
    return {
        "ok": True,
        "operation": "knowledge_read",
        "view": BUNDLE_VIEW,
        "state": "refused",
        "repositoryId": repository_id,
        "refusalCode": code,
        "refusalDetail": detail,
    }


def _answer(
    built: BuiltBundle,
    report: Path,
    markdown_report: Path,
    request: BundleRequest,
    repository_id: str,
) -> dict[str, Any]:
    document = built.document
    formatted_bytes = formatted_read_bytes(built.markdown)
    estimated_reads = max(1, math.ceil(formatted_bytes / TARGET_SINGLE_READ_MD_BYTES))
    payload = {
        "state": document.get("state"),
        "incomplete": document.get("incomplete"),
        "truncated": document.get("truncated"),
        "truncationReason": document.get("truncationReason"),
        "bundleDigest": document.get("bundleDigest"),
        "gitMeta": document.get("gitMeta"),
        "summary": document.get("summary"),
        "obligationsSummary": obligation_mcp_summary(document.get("obligations")),
        "formattedBytes": formatted_bytes,
        "estimatedReads": estimated_reads,
        "report": report.as_posix(),
        "markdownReport": markdown_report.as_posix(),
        "readOn": _READ_ON,
    }
    if isinstance(formal := document.get("formalImpact"), Mapping):
        payload["formalImpactSummary"] = {
            "state": formal.get("state"),
            "totalClaims": formal.get("totalClaims", 0),
            "affectedClaimCount": formal.get("affectedClaimCount", 0),
            "affectedPackageCount": formal.get("affectedPackageCount", 0),
            "statusCounts": formal.get("statusCounts", {}),
        }
    return {
        "ok": True,
        "operation": "knowledge_read",
        "view": BUNDLE_VIEW,
        "state": "view",
        "repositoryId": repository_id,
        "memoryRoot": _memory_root(request),
        "payload": payload,
        "report": report.as_posix(),
        "readOn": {"how": _READ_ON},
    }


def _memory_root(request: BundleRequest) -> str | None:
    if request.memory_worktree is not None:
        return request.memory_worktree.as_posix()
    if request.contract_path is None:
        return None
    try:
        contract = load_contract(request.contract_path)
    except (ValueError, OSError):
        return None
    worktree = contract.memory_worktree
    return None if worktree is None else worktree.as_posix()


# --------------------------------------------------------------------------------------------------
# Sides
# --------------------------------------------------------------------------------------------------


def _resolve(request: BundleRequest) -> _Sides:
    return (
        _contract_sides(request) if request.contract_path is not None else _explicit_sides(request)
    )


def _contract_sides(request: BundleRequest) -> _Sides:
    assert request.contract_path is not None
    try:
        contract = load_contract(request.contract_path)
    except (ValueError, OSError) as error:
        raise BundleRefusal(
            "invalid-input",
            f"contractPath {request.contract_path} cannot be loaded as a worktree contract: "
            f"{error}; pass a leaf's series contract",
        ) from error
    if contract.kind != "leaf":
        raise BundleRefusal(
            "invalid-input",
            f"contractPath {request.contract_path} names a {contract.kind} contract; the "
            "curation bundle reads one leaf's contract",
        )
    if contract.memory_worktree is None and request.memory_worktree is None:
        raise BundleRefusal(
            "invalid-input",
            f"contractPath {request.contract_path} names no memory worktree, so no candidate "
            "memory can be compared",
        )
    effective_memory = (
        request.memory_worktree.resolve()
        if request.memory_worktree is not None
        else contract.memory_worktree
    )
    assert effective_memory is not None
    effective_contract = (
        replace(contract, memory_worktree=effective_memory)
        if request.memory_worktree is not None
        else contract
    )
    try:
        memory_base = recorded_memory_base(effective_contract)
    except RecordedMemoryBaseError as error:
        raise BundleIncomplete("K_B", str(error)) from error
    try:
        expected_effects = leaf_expected_effects(effective_contract)
        maintenance_scope = leaf_maintenance_scope(effective_contract)
        consolidation = leaf_consolidation_list(effective_contract)
    except LeafDocumentUnresolved as error:
        raise BundleIncomplete("leaf task document", str(error)) from error
    return _sides(
        _SideSpec(
            code_repository=effective_contract.code_repo_path,
            base=effective_contract.code_base_commit,
            candidate=None,
            code_worktree=effective_contract.code_worktree,
            memory_repository=effective_contract.memory_repo_path or effective_memory,
            memory_base=memory_base,
            memory_candidate=effective_memory,
            owner=effective_contract.leaf_id or effective_contract.task_name,
            contract_path=request.contract_path,
            contract=effective_contract,
            expected_effects=expected_effects,
            maintenance_scope=maintenance_scope,
            consolidation=consolidation,
        )
    )


def _explicit_sides(request: BundleRequest) -> _Sides:
    missing = [
        flag
        for flag, value in (
            ("--code", request.code_repository),
            ("--base", request.base),
            ("--memory", request.memory_repository),
            ("--memory-base", request.memory_base),
        )
        if value is None
    ]
    if missing:
        raise BundleRefusal("invalid-input", f"missing {', '.join(missing)}")
    if (request.candidate is None) == (request.code_worktree is None):
        raise BundleRefusal("invalid-input", "name exactly one of --candidate and --code-worktree")
    if (request.memory_candidate is None) == (request.memory_worktree is None):
        raise BundleRefusal(
            "invalid-input", "name exactly one of --memory-candidate and --memory-worktree"
        )
    assert request.code_repository is not None and request.memory_repository is not None
    assert request.base is not None and request.memory_base is not None
    memory_candidate = (
        request.memory_candidate if request.memory_worktree is None else request.memory_worktree
    )
    assert memory_candidate is not None
    return _sides(
        _SideSpec(
            code_repository=request.code_repository,
            base=request.base,
            candidate=request.candidate,
            code_worktree=request.code_worktree,
            memory_repository=request.memory_repository,
            memory_base=request.memory_base,
            memory_candidate=memory_candidate,
            owner=request.owner,
            contract_path=None,
        )
    )


@dataclass(frozen=True)
class _SideSpec:
    """The sides one bundle call names, before any of them is read."""

    code_repository: Path
    base: str
    candidate: str | None
    code_worktree: Path | None
    memory_repository: Path
    memory_base: str
    memory_candidate: str | Path
    owner: str | None
    contract_path: Path | None
    contract: WorktreeContract | None = None
    expected_effects: tuple[Declaration, ...] | None = None
    maintenance_scope: bool = False
    consolidation: Listing | None = None


def _sides(spec: _SideSpec) -> _Sides:
    base_tree = _tree_of(spec.code_repository, spec.base, "B")
    capture: WorktreeCapture | None = None
    try:
        if spec.candidate is not None:
            candidate_tree = _tree_of(spec.code_repository, spec.candidate, "C")
            code_state = "commit"
        else:
            assert spec.code_worktree is not None
            try:
                capture = capture_worktree(spec.code_worktree)
            except WorktreeCaptureError as error:
                raise BundleIncomplete("C", str(error)) from error
            candidate_tree = capture.tree_id
            code_state = "working-tree"
        code = CodeTrees.open(
            spec.code_repository,
            base_tree,
            candidate_tree,
            object_inputs=None if capture is None else capture.object_directory,
        )
        candidate_snapshot = _snapshot(spec.memory_repository, spec.memory_candidate, "K_C")
        base_side, coverage, base_snapshot, converted_base = _knowledge_sides(
            spec.memory_repository,
            spec.memory_base,
            candidate_snapshot,
            spec.code_repository,
            spec.base,
        )
        candidate_side = _knowledge_side("K_C", candidate_snapshot)
        pairing = {
            "codeRepository": str(spec.code_repository),
            "base": {"commit": spec.base, "tree": base_tree},
            "candidate": {"tree": candidate_tree},
            "memoryRepository": str(spec.memory_repository),
            "memoryBase": {"commit": spec.memory_base, "tree": base_snapshot.key},
            "memoryCandidate": {
                "tree": candidate_snapshot.key,
                "location": candidate_snapshot.location,
            },
        }
        meta = {
            "owner": spec.owner,
            "codeRepository": str(spec.code_repository),
            "baseCommit": spec.base,
            "baseTree": base_tree,
            "candidateTree": candidate_tree,
            "codeState": code_state,
            "memoryRepository": str(spec.memory_repository),
            "memoryBaseCommit": spec.memory_base,
            "memoryBaseTree": base_snapshot.key,
            "memoryCandidateTree": candidate_snapshot.key,
        }
        return _Sides(
            code=code,
            base=base_side,
            candidate=candidate_side,
            pairing=pairing,
            coverage=coverage,
            meta=meta,
            memory_root=(
                spec.memory_candidate.as_posix()
                if isinstance(spec.memory_candidate, Path)
                else None
            ),
            owner=spec.owner,
            contract_path=spec.contract_path,
            capture=capture,
            contract=spec.contract,
            expected_effects=spec.expected_effects,
            maintenance_scope=spec.maintenance_scope,
            consolidation=spec.consolidation,
            memory_repository=spec.memory_repository,
            memory_base=spec.memory_base,
            converted_base=converted_base,
        )
    except BaseException:
        if capture is not None:
            capture.close()
        raise


def _tree_of(repository: Path, revision: str, name: str) -> str:
    try:
        result = run_git(
            repository,
            ["rev-parse", "--verify", "--quiet", f"{revision}^{{tree}}"],
            GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
        )
    except Exception as error:
        raise BundleIncomplete(
            name, f"{revision!r} cannot be read in {repository}: {error}"
        ) from error
    tree = result.stdout.strip()
    if result.returncode != 0 or not tree:
        raise BundleIncomplete(name, f"{revision!r} names no tree in {repository}")
    return tree


def _snapshot(repository: Path, where: str | Path, name: str) -> MemoryTreeSnapshot:
    try:
        if isinstance(where, Path):
            return directory_snapshot(where)
        return git_tree_snapshot(repository, where)
    except (MemoryTreeError, OSError, ValueError) as error:
        raise BundleIncomplete(name, f"the memory tree {where} cannot be read: {error}") from error


def _knowledge_sides(
    memory_repository: Path,
    memory_base: str,
    candidate: MemoryTreeSnapshot,
    code_repository: Path,
    code_base: str,
) -> tuple[KnowledgeSide, RouteCoverage, MemoryTreeSnapshot, bool]:
    base_snapshot = _snapshot(memory_repository, memory_base, "K_B")
    base_tree = KnowledgeTree(label="K_B", files=base_snapshot.files)
    candidate_tree = KnowledgeTree(label="K_C", files=candidate.files)
    if not candidate_tree.converted:
        raise BundleIncomplete(
            "K_C", "the candidate memory is not converted memory (it holds no layout marker)"
        )
    try:
        if base_tree.converted:
            return (
                KnowledgeSide.from_snapshot("K_B", base_snapshot),
                _files_coverage(dict(base_snapshot.files)),
                base_snapshot,
                False,
            )
        version = pinned_version(candidate_tree)
        if version is None:
            raise ValueError("the candidate names no conversion version")
        files = converted_base_files(
            memory_repository,
            memory_base,
            code=(code_repository, code_base),
            version=version,
            cache_directory=None,
        )
        label = f"converted:{base_snapshot.key}"
        side = KnowledgeSide.from_tree("K_B", label, KnowledgeTree(label=label, files=files))
        return side, _files_coverage(dict(files)), base_snapshot, True
    except (KnowledgeSideUnreadable, CoverageUnreadable, ValueError, OSError) as error:
        raise BundleIncomplete("K_B", f"the memory base cannot be compared: {error}") from error


def _knowledge_side(label: str, snapshot: MemoryTreeSnapshot) -> KnowledgeSide:
    try:
        return KnowledgeSide.from_snapshot(label, snapshot)
    except KnowledgeSideUnreadable as error:
        raise BundleIncomplete(label, str(error)) from error


def _files_coverage(files: dict[str, bytes]) -> RouteCoverage:
    census = {path: data for path, data in files.items() if path.startswith(_CENSUS_PREFIX)}
    return route_coverage(files, census)


# --------------------------------------------------------------------------------------------------
# The persisted worklist
# --------------------------------------------------------------------------------------------------


def _persisted_worklist(contract_path: Path | None, worklist_digest: Any) -> dict[str, str | None]:
    """``persistedWorklistDigest/Status``: read the enclosure's worklist, never write it."""

    if contract_path is None:
        return {"persistedWorklistDigest": None, "persistedWorklistStatus": "absent"}
    path = contract_path.parent / "knowledge-worklist.json"
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return {"persistedWorklistDigest": None, "persistedWorklistStatus": "absent"}
    except OSError:
        return {"persistedWorklistDigest": None, "persistedWorklistStatus": "stale"}
    try:
        loaded = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {
            "persistedWorklistDigest": f"sha256:{hashlib.sha256(data).hexdigest()}",
            "persistedWorklistStatus": "stale",
        }
    recorded = loaded.get("digest") if isinstance(loaded, Mapping) else None
    if not isinstance(recorded, str):
        recorded = f"sha256:{hashlib.sha256(data).hexdigest()}"
    status = "matches" if recorded == worklist_digest else "stale"
    return {"persistedWorklistDigest": recorded, "persistedWorklistStatus": status}
