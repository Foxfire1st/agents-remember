"""Resolve canonical task-document references and their structural containment.

The task tree is the hierarchy authority.  Spawn ancestry is retained as provenance,
but it never decides who a seat's parent or child is.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from agents_remember.kernel.coordination_context.contract_sidecars import (
    RESERVED_CONTRACT_SIDECARS,
    is_reserved_legacy_sidecar,
)
from agents_remember.models.role_identity import canonical_role
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks.document import (
    LEAF_ROLES,
    MASTER_ROLES,
    REVIEWER_ALTITUDES,
    SPRINT_ROLES,
    LeafPlacement,
    SprintExecutionGraph,
    SprintExecutionNode,
    TaskDocument,
    derived_leaf_placement,
)
from agents_remember.tasks.readiness import master_is_terminal
from agents_remember.tasks.sprint_membership_refusal import missing_master_detail
from agents_remember.tasks.store import (
    TaskDocSourceSnapshot,
    read_task_doc_with_source,
)
from agents_remember.tasks.task_paths import iter_task_documents

TaskAltitude = Literal["sprint", "master", "leaf"]

# SPRINT_ROLES / MASTER_ROLES / LEAF_ROLES keep their canonical home in
# ``tasks.document`` (the SprintSeat schema validates against them); this module
# re-exports them for the altitude checks below and existing importers.


class TaskDocumentRefError(ValueError):
    """A task document or containment relation could not resolve exactly once."""

    def __init__(self, status: str, detail: str) -> None:
        self.status = status
        super().__init__(detail)


class CommandedMasterMissingError(TaskDocumentRefError):
    """A sprint commands a master that resolves to no live master.

    The detail is product-authored: it names the sprint, the master, where the master was found
    under ``0_archive/`` and the operation that repairs the sprint. A caller that otherwise bounds
    a topology failure to its status may therefore show this detail as it is.
    """

    def __init__(self, detail: str) -> None:
        super().__init__("task-execution-graph-membership-invalid", detail)


def refuse_segment_nodes_on_atomic_masters(
    nodes: list[SprintExecutionNode],
    nature_by_ref: Mapping[TaskDocumentRef, str | None],
) -> None:
    """Refuse segment nodes on atomic masters (atomic masters are lump-only).

    Shared by ``TaskDocumentTopology.validate_execution_topology`` and the graph
    authoring draft check so the node-kind rule has one home and one refusal
    dialect.
    """

    for node in nodes:
        if node.kind == "segment" and nature_by_ref.get(node.ref) == "atomic":
            raise TaskDocumentRefError(
                "task-execution-graph-node-kind-invalid",
                f"atomic master {node.ref.key} admits lump nodes only; refused segment "
                f"node with leafIds={node.leafIds!r}",
            )


@dataclass(frozen=True)
class ResolvedTaskDocument:
    ref: TaskDocumentRef
    path: Path
    document: TaskDocument


@dataclass(frozen=True)
class MasterLeafPlacement:
    """One commanded master's live leaf-to-segment placement report (L11-R2/R6).

    Read paths surface ``placement.unknown_leaf_ids`` and
    ``placement.unplaced_leaf_ids`` as facts; only the graph-authoring write path
    refuses an incomplete partition.
    """

    master: ResolvedTaskDocument
    placement: LeafPlacement


class TaskDocumentTopology:
    """Read-only resolver for one coordination root's canonical task hierarchy."""

    def __init__(
        self,
        coordination_root: Path,
        *,
        accepted_sources: Sequence[TaskDocSourceSnapshot] = (),
        source_observer: Callable[[TaskDocSourceSnapshot], None] | None = None,
    ) -> None:
        self.coordination_root = coordination_root.resolve()
        self._accepted_sources = {
            source.json_path.resolve(strict=False): source for source in accepted_sources
        }
        self._source_observer = source_observer

    def resolve(
        self,
        ref: TaskDocumentRef,
        overrides: Mapping[TaskDocumentRef, TaskDocument] | None = None,
    ) -> ResolvedTaskDocument:
        if overrides is not None and (document := overrides.get(ref)) is not None:
            root = self._repo_root(ref.repository)
            path = (root / ref.path).resolve(strict=False)
            if not path.is_relative_to(root):
                raise TaskDocumentRefError(
                    "task-document-outside-root",
                    f"task document {ref.path!r} escapes tasks/{ref.repository}",
                )
            if document.repo != ref.repository:
                raise TaskDocumentRefError(
                    "task-document-repo-mismatch",
                    f"task document {ref.key} declares repo {document.repo!r}",
                )
            return ResolvedTaskDocument(ref=ref, path=path, document=document)
        path = self.path_for_ref(ref)
        source = self._accepted_sources.get(path)
        if (source is None and not path.is_file()) or (
            source is not None and source.json_bytes is None
        ):
            raise TaskDocumentRefError(
                "task-document-not-found", f"task document does not exist: {path}"
            )
        try:
            if source is None:
                document, source = read_task_doc_with_source(path)
                self._accepted_sources[path] = source
                if self._source_observer is not None:
                    self._source_observer(source)
            else:
                assert source.json_bytes is not None
                document = TaskDocument.model_validate_json(source.json_bytes)
        except (OSError, ValueError) as exc:
            raise TaskDocumentRefError(
                "task-document-invalid", f"cannot read task document {path}: {exc}"
            ) from exc
        if document.repo != ref.repository:
            raise TaskDocumentRefError(
                "task-document-repo-mismatch",
                f"task document {path} declares repo {document.repo!r}, expected {ref.repository!r}",
            )
        return ResolvedTaskDocument(ref=ref, path=path, document=document)

    def path_for_ref(self, ref: TaskDocumentRef) -> Path:
        """Return the exact confined JSON path without requiring it to exist."""

        root = self._repo_root(ref.repository)
        path = (root / ref.path).resolve(strict=False)
        if not path.is_relative_to(root):
            raise TaskDocumentRefError(
                "task-document-outside-root",
                f"task document {ref.path!r} escapes tasks/{ref.repository}",
            )
        return path

    def canonical_ref(self, repository: str, path: str | Path) -> TaskDocumentRef:
        """Confine an absolute or repository-relative path and return its canonical reference."""

        root = self._repo_root(repository)
        supplied = Path(path)
        resolved = (supplied if supplied.is_absolute() else root / supplied).resolve(strict=False)
        if not resolved.is_relative_to(root):
            raise TaskDocumentRefError(
                "task-document-outside-root",
                f"task document {str(path)!r} is outside tasks/{repository}",
            )
        ref = TaskDocumentRef(repository=repository, path=resolved.relative_to(root).as_posix())
        return self.resolve(ref).ref

    def _is_skippable_legacy_sidecar(self, path: Path, root: Path) -> bool:
        """Skip only confined regular non-symlink reserved (basename, schema) sidecars."""

        if path.name not in RESERVED_CONTRACT_SIDECARS:
            return False
        resolved = path.resolve(strict=False)
        source = self._accepted_sources.get(resolved)
        if source is not None:
            if source.json_bytes is None:
                return False
            return is_reserved_legacy_sidecar(path, root=root, preloaded_bytes=source.json_bytes)
        return is_reserved_legacy_sidecar(path, root=root)

    def _inspect_listed_json_entry(self, path: Path) -> None:
        """Refuse symlinks, non-regular entries, and mid-walk vanishings on listed JSON files."""

        try:
            st = os.lstat(path)
        except FileNotFoundError as exc:
            raise TaskDocumentRefError(
                "task-document-vanished",
                f"task document disappeared during lookup: {path}",
            ) from exc
        except OSError as exc:
            raise TaskDocumentRefError(
                "task-document-invalid",
                f"cannot inspect task document {path}: {exc}",
            ) from exc
        if stat.S_ISLNK(st.st_mode):
            raise TaskDocumentRefError(
                "task-document-invalid",
                f"refusing symlink task document entry: {path}",
            )
        if not stat.S_ISREG(st.st_mode):
            raise TaskDocumentRefError(
                "task-document-invalid",
                f"task document entry is not a regular file: {path}",
            )

    def ref_for_id(
        self, repository: str, directory: str | Path, document_id: str
    ) -> TaskDocumentRef:
        """Resolve exactly one JSON-primary task document by its declared id."""

        root = self._repo_root(repository)
        supplied = Path(directory)
        resolved_directory = (supplied if supplied.is_absolute() else root / supplied).resolve(
            strict=False
        )
        if not resolved_directory.is_relative_to(root):
            raise TaskDocumentRefError(
                "task-document-outside-root",
                f"task directory {str(directory)!r} is outside tasks/{repository}",
            )
        matches: list[TaskDocumentRef] = []
        for path in sorted(resolved_directory.glob("*.json")):
            self._inspect_listed_json_entry(path)
            if self._is_skippable_legacy_sidecar(path, root):
                continue
            try:
                ref = self.canonical_ref(repository, path)
                resolved_doc = self.resolve(ref)
            except TaskDocumentRefError as exc:
                if exc.status == "task-document-not-found":
                    raise TaskDocumentRefError(
                        "task-document-vanished",
                        f"task document disappeared during lookup: {path}",
                    ) from exc
                raise
            if resolved_doc.document.id == document_id:
                matches.append(ref)
        if len(matches) != 1:
            raise TaskDocumentRefError(
                "task-document-id-ambiguous" if matches else "task-document-not-found",
                f"task id {document_id!r} resolved to {len(matches)} documents in "
                f"{resolved_directory}",
            )
        return matches[0]

    def altitude(self, ref: TaskDocumentRef) -> TaskAltitude:
        resolved = self.resolve(ref)
        if resolved.document.kind != "master":
            self.parent(ref)
            return "leaf"
        parents = self._sprint_parents(resolved)
        if resolved.document.is_sprint:
            if parents:
                raise TaskDocumentRefError(
                    "task-document-altitude-ambiguous",
                    f"task document {ref.key} both commands masters and is commanded by a sprint",
                )
            return "sprint"
        if len(parents) == 1:
            return "master"
        if not parents and resolved.document.executionNature != "organizational":
            # Explicit atomic or nature-less legacy master (L13-R5e): a standalone
            # master resolves as a master without migration; only an explicit
            # organizational standalone master stays a dead-end.
            return "master"
        if not parents:
            raise TaskDocumentRefError(
                "task-document-parent-missing",
                f"master task document {ref.key} is not commanded by a sprint document",
            )
        raise TaskDocumentRefError(
            "task-document-parent-ambiguous",
            f"master task document {ref.key} is commanded by multiple sprint documents",
        )

    def parent(self, ref: TaskDocumentRef) -> TaskDocumentRef | None:
        resolved = self.resolve(ref)
        if resolved.document.kind != "master":
            return self._leaf_parent(resolved).ref
        parents = self._sprint_parents(resolved)
        if (
            resolved.document.is_sprint or resolved.document.executionNature != "organizational"
        ) and not parents:
            # Standalone sprint, or a standalone master: an explicit atomic nature
            # or the atomic-sequential default (L13-R5e) — either way no parent edge.
            return None
        if len(parents) == 1:
            return parents[0].ref
        status = "task-document-parent-missing" if not parents else "task-document-parent-ambiguous"
        raise TaskDocumentRefError(status, f"cannot resolve one parent for {ref.key}")

    def validate_role(self, ref: TaskDocumentRef, role: str) -> TaskAltitude:
        role = canonical_role(role)
        expected = (
            frozenset({"sprint", "master"})
            if role == "investigator"
            else REVIEWER_ALTITUDES
            if role == "reviewer"
            else frozenset({"sprint"})
            if role in SPRINT_ROLES
            else frozenset({"master"})
            if role in MASTER_ROLES
            else frozenset({"leaf"})
            if role in LEAF_ROLES
            else frozenset()
        )
        if not expected:
            raise TaskDocumentRefError(
                "seat-role-unsupported", f"role {role!r} has no structural task altitude"
            )
        actual = self.altitude(ref)
        if actual not in expected:
            expected_label = "/".join(sorted(expected))
            raise TaskDocumentRefError(
                "seat-role-altitude-mismatch",
                f"role {role!r} requires a {expected_label} document, got {actual}: {ref.key}",
            )
        return actual

    def children(self, ref: TaskDocumentRef) -> tuple[TaskDocumentRef, ...]:
        resolved = self.resolve(ref)
        altitude = self.altitude(ref)
        if altitude == "leaf":
            return ()
        if altitude == "master":
            children: list[TaskDocumentRef] = []
            for item in resolved.document.subTasks:
                if not item.file:
                    continue
                candidate = (resolved.path.parent / item.file).with_suffix(".json")
                if candidate.is_file():
                    children.append(self.canonical_ref(ref.repository, candidate))
            return tuple(dict.fromkeys(children))
        return tuple(parent.ref for parent in self._commanded_masters(resolved))

    def commanded_masters(
        self,
        sprint: ResolvedTaskDocument,
        *,
        overrides: Mapping[TaskDocumentRef, TaskDocument] | None = None,
    ) -> tuple[ResolvedTaskDocument, ...]:
        """The sprint's exact alias-commanded masters, honoring pending overrides.

        Unlike ``children`` this never re-resolves the sprint from disk, so it works
        for a candidate sprint document that has not been published yet.
        """

        return self._commanded_masters_exact(sprint, overrides or {})

    def validate_execution_topology(
        self,
        sprint_ref: TaskDocumentRef,
        *,
        overrides: Mapping[TaskDocumentRef, TaskDocument] | None = None,
    ) -> tuple[ResolvedTaskDocument, ...]:
        """Validate one sprint's exact commanded membership and execution contract.

        Legacy documents remain parseable so graph authoring can inspect them. They
        never acquire inferred meaning: the first topology consumer reports a
        migration-required status until both the sprint graph and every commanded
        master's execution nature exist (bootstrap: ``task_doc.author_execution_graph``).
        """

        candidates = overrides or {}
        sprint = self.resolve(sprint_ref, candidates)
        if not sprint.document.is_sprint:
            raise TaskDocumentRefError(
                "task-execution-graph-sprint-required",
                f"execution graph requires an orchestration sprint: {sprint_ref.key}",
            )
        graph = sprint.document.executionGraph
        if graph is None and not sprint.document.orchestrates:
            # A sprint that lost its last master commands nothing: there is no membership to
            # validate and no graph to migrate to until a master is attached again.
            return ()
        if graph is None:
            raise TaskDocumentRefError(
                "task-execution-topology-migration-required",
                f"orchestration sprint {sprint_ref.key} has no executionGraph; "
                "bootstrap one with task_doc.author_execution_graph",
            )
        commanded = self._commanded_masters_exact(sprint, candidates)
        commanded_refs = {master.ref for master in commanded}
        graph_refs = set(graph.master_refs())
        if graph_refs != commanded_refs:
            missing = sorted(ref.key for ref in commanded_refs - graph_refs)
            extra = sorted(ref.key for ref in graph_refs - commanded_refs)
            raise TaskDocumentRefError(
                "task-execution-graph-membership-invalid",
                f"executionGraph membership must exactly match orchestrates; "
                f"missing={missing!r}, extra={extra!r}",
            )
        nature_by_ref: dict[TaskDocumentRef, str | None] = {}
        for master in commanded:
            if master.document.executionNature is None:
                raise TaskDocumentRefError(
                    "task-execution-topology-migration-required",
                    f"commanded master {master.ref.key} has no executionNature; "
                    "set one with task_doc.author_execution_graph (set_nature)",
                )
            nature_by_ref[master.ref] = master.document.executionNature
        refuse_segment_nodes_on_atomic_masters(graph.nodes, nature_by_ref)
        self.validate_sprint_linkage(sprint_ref, overrides=candidates)
        return commanded

    def validate_sprint_linkage(
        self,
        sprint_ref: TaskDocumentRef,
        *,
        overrides: Mapping[TaskDocumentRef, TaskDocument] | None = None,
    ) -> None:
        """Hard-fail NEW-shape sprint↔master linkage drift (L14-R5).

        Every subTasks row carrying a typed ``masterRef`` must resolve to exactly one
        master document the sprint commands (orchestrates membership), no two rows may
        type the same master, and the target may not itself orchestrate. Legacy rows
        (seat-doc ``file``, no ``masterRef``) are not checked here — they are reported
        as drift facts by ``linkage_report`` instead (L14-R7 backward tolerance).
        """

        candidates = overrides or {}
        sprint = self.resolve(sprint_ref, candidates)
        linked = [row for row in sprint.document.subTasks if row.masterRef is not None]
        if not linked:
            return
        # The schema confines masterRef rows to orchestration sprints, so the document
        # here always commands masters; only the typed rows themselves are checked.
        commanded_refs = {
            master.ref for master in self._commanded_masters_exact(sprint, candidates)
        }
        seen: set[TaskDocumentRef] = set()
        for row in linked:
            ref = cast(TaskDocumentRef, row.masterRef)
            if ref.repository != sprint.ref.repository:
                raise TaskDocumentRefError(
                    "task-sprint-linkage-cross-repo",
                    f"row {row.number!r} links outside the sprint repository: {ref.key}",
                )
            resolved = self.resolve(ref, candidates)
            if resolved.document.kind != "master" or resolved.document.is_sprint:
                raise TaskDocumentRefError(
                    "task-sprint-linkage-target-not-a-master",
                    f"row {row.number!r} masterRef must name a commanded master document, "
                    f"got {ref.key}",
                )
            if ref in seen:
                raise TaskDocumentRefError(
                    "task-sprint-linkage-row-duplicate",
                    f"multiple rows link the same master {ref.key}",
                )
            seen.add(ref)
            if ref not in commanded_refs:
                raise TaskDocumentRefError(
                    "task-sprint-linkage-membership-invalid",
                    f"row {row.number!r} links {ref.key}, which orchestrates does not command",
                )

    def execution_leaf_placement(
        self,
        sprint_ref: TaskDocumentRef,
        *,
        overrides: Mapping[TaskDocumentRef, TaskDocument] | None = None,
    ) -> tuple[MasterLeafPlacement, ...]:
        """Return each commanded master's live leaf placement after topology validation.

        The re-validation hook (L11-R6): computed against the master's *live* subTasks
        rows, so a leaf set that changed after graph authoring shows up as unknown or
        unplaced facts. Lump-only masters report an empty placement.
        """

        candidates = overrides or {}
        masters = self.validate_execution_topology(sprint_ref, overrides=overrides)
        sprint = self.resolve(sprint_ref, candidates)
        graph = sprint.document.executionGraph
        if graph is None:  # pragma: no cover - validate_execution_topology already refused
            raise TaskDocumentRefError(
                "task-execution-topology-migration-required",
                f"orchestration sprint {sprint_ref.key} has no executionGraph",
            )
        resolved = {master.ref for master in masters if master_is_terminal(master.document)}
        return tuple(
            MasterLeafPlacement(
                master=master,
                placement=derived_leaf_placement(
                    graph,
                    master.ref,
                    [row.number for row in master.document.subTasks],
                    resolved,
                ),
            )
            for master in masters
        )

    def execution_waves(self, sprint_ref: TaskDocumentRef) -> list[list[SprintExecutionNode]]:
        """Return the graph-derived waves after exact cross-document validation."""

        sprint = self.resolve(sprint_ref)
        self.validate_execution_topology(sprint_ref, overrides={sprint_ref: sprint.document})
        graph = cast(SprintExecutionGraph, sprint.document.executionGraph)
        return graph.derived_waves()

    def execution_sprints_affected_by_master(
        self,
        master_ref: TaskDocumentRef,
        *,
        original: TaskDocument | None,
        candidate: TaskDocument,
    ) -> tuple[ResolvedTaskDocument, ...]:
        """Return every sprint whose alias-based command may change under a master edit."""

        aliases = {Path(master_ref.path).parent.name, candidate.id, candidate.title}
        if original is not None:
            aliases.update({original.id, original.title})
        return tuple(
            sprint
            for sprint in repository_master_documents(self, master_ref.repository)
            if sprint.ref != master_ref
            and sprint.document.orchestrates
            and aliases.intersection(sprint.document.orchestrates)
        )

    def projection_sprints_affected_by_master(
        self,
        master_ref: TaskDocumentRef,
        *,
        original: TaskDocument | None,
        candidate: TaskDocument,
        overrides: Mapping[TaskDocumentRef, TaskDocument] | None = None,
    ) -> tuple[ResolvedTaskDocument, ...]:
        """Return readable projection consumers without promoting unrelated parse failures.

        Projection refresh is derived after authoritative task publication.  One malformed
        unrelated task document has no authority to veto that write; its own projection reader
        remains fail-closed when addressed.  Strict execution-topology callers continue to use
        :meth:`execution_sprints_affected_by_master`.
        """

        aliases = {Path(master_ref.path).parent.name, candidate.id, candidate.title}
        if original is not None:
            aliases.update({original.id, original.title})
        candidates = overrides or {}
        sprints: list[ResolvedTaskDocument] = []
        for ref in self._master_document_refs(master_ref.repository, overrides=candidates):
            if ref == master_ref:
                continue
            try:
                sprint = self.resolve(ref, candidates)
            except TaskDocumentRefError:
                continue
            if (
                sprint.document.kind == "master"
                and sprint.document.orchestrates
                and aliases.intersection(sprint.document.orchestrates)
            ):
                sprints.append(sprint)
        return tuple(sprints)

    def _repo_root(self, repository: str) -> Path:
        return (self.coordination_root / "tasks" / repository).resolve(strict=False)

    def _leaf_parent(self, leaf: ResolvedTaskDocument) -> ResolvedTaskDocument:
        parent_path = leaf.path.parent / "task.json"
        parent_ref = self.canonical_ref(leaf.ref.repository, parent_path)
        parent = self.resolve(parent_ref)
        if parent.document.kind != "master":
            raise TaskDocumentRefError(
                "task-document-parent-invalid", f"leaf parent is not a master: {parent_path}"
            )
        names = {leaf.path.name, leaf.path.stem, leaf.document.id}
        declared = any(
            item.number == leaf.document.id
            or (item.file and (Path(item.file).name in names or Path(item.file).stem in names))
            for item in parent.document.subTasks
        )
        if not declared:
            raise TaskDocumentRefError(
                "task-document-parent-missing",
                f"leaf {leaf.ref.key} is not declared by {parent.ref.key}",
            )
        return parent

    def _master_document_refs(
        self,
        repository: str,
        *,
        overrides: Mapping[TaskDocumentRef, TaskDocument] | None = None,
    ) -> tuple[TaskDocumentRef, ...]:
        root = self._repo_root(repository)
        refs: set[TaskDocumentRef] = set()
        if root.is_dir():
            # Canonical masters live exactly at ``tasks/<repo>/<task>/task.json``,
            # and the one walker of MIK-R83 rule 1 yields those task folders: a
            # copy under notes/, reports/ or an enclosure folder is never met, so
            # a valid-schema historical copy is never admitted as a live master.
            for candidate in iter_task_documents(root):
                refs.add(
                    TaskDocumentRef(
                        repository=repository,
                        path=(candidate.relative_to(root)).as_posix(),
                    )
                )
        for ref in overrides or {}:
            parts = Path(ref.path).parts
            if (
                ref.repository == repository
                and parts
                and parts[-1] == "task.json"
                and "0_archive" not in parts
                and "enclosures" not in parts
            ):
                refs.add(ref)
        return tuple(sorted(refs, key=lambda ref: ref.key))

    def _sprint_parents(self, master: ResolvedTaskDocument) -> tuple[ResolvedTaskDocument, ...]:
        names = {
            master.path.parent.name,
            master.document.id,
            master.document.title,
        }
        return tuple(
            candidate
            for candidate in repository_master_documents(self, master.ref.repository)
            if candidate.ref != master.ref
            and candidate.document.orchestrates
            and any(name in names for name in candidate.document.orchestrates)
        )

    def _commanded_masters(self, sprint: ResolvedTaskDocument) -> tuple[ResolvedTaskDocument, ...]:
        commanded = set(sprint.document.orchestrates)
        matches: list[ResolvedTaskDocument] = []
        for candidate in repository_master_documents(self, sprint.ref.repository):
            if candidate.ref == sprint.ref:
                continue
            names = {candidate.path.parent.name, candidate.document.id, candidate.document.title}
            if commanded.intersection(names):
                matches.append(candidate)
        return tuple(matches)

    def _commanded_masters_exact(
        self,
        sprint: ResolvedTaskDocument,
        overrides: Mapping[TaskDocumentRef, TaskDocument],
    ) -> tuple[ResolvedTaskDocument, ...]:
        commanded = set(sprint.document.orchestrates)
        available: dict[TaskDocumentRef, ResolvedTaskDocument] = {}
        for ref in self._master_document_refs(
            sprint.ref.repository,
            overrides=overrides,
        ):
            if ref == sprint.ref:
                continue
            try:
                candidate = self.resolve(ref, overrides)
            except TaskDocumentRefError:
                # Exact sprint membership is addressed by the declared directory alias, id, or
                # title.  An unreadable document at a different canonical directory address owns
                # none of those readable facts and cannot veto this sprint.  A directly addressed
                # directory remains fail-closed.  This is one scoped resolver policy, not a second
                # reader or a compatibility fallback.
                if Path(ref.path).parent.name in commanded:
                    raise
                continue
            if candidate.document.kind == "master":
                available[ref] = candidate
        resolved: list[ResolvedTaskDocument] = []
        for commanded_name in sprint.document.orchestrates:
            matches = [
                candidate
                for candidate in available.values()
                if commanded_name
                in {
                    candidate.path.parent.name,
                    candidate.document.id,
                    candidate.document.title,
                }
            ]
            if not matches:
                raise CommandedMasterMissingError(
                    missing_master_detail(self.coordination_root, sprint.ref, commanded_name)
                )
            if len(matches) != 1:
                found = ", ".join(sorted(candidate.ref.key for candidate in matches))
                raise TaskDocumentRefError(
                    "task-execution-graph-membership-invalid",
                    f"orchestrates entry {commanded_name!r} of sprint {sprint.ref.key} resolves "
                    f"to {len(matches)} masters ({found}); an entry names exactly one. Give the "
                    "master that is not meant an id and a title of its own (task_doc.set_field "
                    "on that master), or replace the entry by the folder name of the master that "
                    "is meant (task_doc.set_field with fields={orchestrates:[...]} on the "
                    "sprint), before topology use",
                )
            resolved.append(matches[0])
        refs = [master.ref for master in resolved]
        if len(refs) != len(set(refs)):
            raise TaskDocumentRefError(
                "task-execution-graph-membership-invalid",
                "orchestrates contains multiple aliases for the same commanded master",
            )
        return tuple(resolved)


def _sorted_directories(directory: Path) -> list[Path]:
    """The child directories of ``directory``, sorted, without following symlinks.

    A folder that cannot be listed contributes nothing, exactly as the recursive
    glob this bounded walk replaced behaved.
    """
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return []
    return [entry for entry in entries if entry.is_dir() and not entry.is_symlink()]


def repository_master_documents(
    topology: TaskDocumentTopology,
    repository: str,
) -> tuple[ResolvedTaskDocument, ...]:
    """Return every canonical master document in one repository task tree.

    Branch authority is repository-global: a leaf under one sprint must not claim another
    sprint's super or atomic integration ref. Repository census is a module-level query over
    topology primitives rather than another responsibility on the topology object itself.
    """

    documents: list[ResolvedTaskDocument] = []
    for ref in topology._master_document_refs(repository):
        resolved = topology.resolve(ref)
        if resolved.document.kind == "master":
            documents.append(resolved)
    return tuple(documents)
