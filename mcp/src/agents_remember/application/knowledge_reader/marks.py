"""The two record kinds whose state is read off the code: weaknesses and dependents.

**A weakness.** The record is read as written, and its anchor is observed at the
selection's code tree with the same rule every entry uses
(:func:`~agents_remember.application.knowledge_currentness.observe.observe_entry`): the row says
``anchorState: current`` when the recorded content still stands at the symbol, ``stale`` when it
moved or the symbol no longer resolves, and ``unverifiable`` when no code tree was resolved, naming
why. Nothing is refused for a stale anchor; the row is marked.

**A dependent.** Whether a document is stale is *derived and never stored*. A
link has moved when

* an ``anchor`` link's recorded content no longer stands at its anchor at the read's code tree (the
  observation above), when the locator no longer resolves, or when the file is gone;
* a ``file`` link's path holds a different blob at that tree, or is gone;
* a ``record`` link's stored ``revision`` differs from the recorded one.

A dependent is stale when at least one link has moved, current when none has, and unverifiable when
a link cannot be observed at all. The row names every link that moved with what was observed.

Nothing here writes, and no byte of a record changes when its document becomes stale.
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from packaging.version import VERSION_PATTERN
from pydantic import ValidationError

from agents_remember.application.knowledge_currentness.observe import (
    CodeTree,
    EntryObservation,
    OpenedCodeTree,
    observe_entry,
    open_code_tree,
)
from agents_remember.application.knowledge_query_formatting import normalize_repo_path
from agents_remember.application.knowledge_reader.deferrals import (
    derive_deferrals,
    infer_reading_leaf,
    opened_code_files,
)
from agents_remember.application.knowledge_reader.marks_compact import (
    compact_dependent_rows,
)
from agents_remember.application.knowledge_reader.selection import READ_FAILURES, ReaderSelection
from agents_remember.application.knowledge_reader.weakness_closure import closure_document
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git,
)
from agents_remember.memory.knowledge_index import Entry, KnowledgeIndex
from agents_remember.models.knowledge_files.records import (
    DependentFileLink,
    DependentRecord,
    WeaknessRecord,
)
from agents_remember.tasks.task_facts import TaskFact, load_task_facts

PRODUCT_VERSION_FILE = "mcp/pyproject.toml"

__all__ = [
    "DEPENDENT_VIEW",
    "FILE_GONE_REASON",
    "MISSING_RECORD_PREFIX",
    "WEAKNESS_VIEW",
    "DependentRead",
    "WeaknessRead",
    "compact_dependent_rows",
    "dependent_counts",
    "dependent_detail",
    "dependent_list",
    "dependent_state",
    "open_weakness_counts",
    "open_weakness_counts_in",
    "weakness_list",
]

WEAKNESS_VIEW: Final = "weakness"
DEPENDENT_VIEW: Final = "dependent"
FILE_GONE_REASON: Final = "the file is gone"
MISSING_RECORD_PREFIX: Final = "the tree holds no record "

_MOVED: Final = frozenset({"stale", "moved_or_absent"})


@dataclass(frozen=True)
class AnchorObservation:
    """A weakness anchor or a dependent anchor link at one code tree."""

    state: str
    reason: str | None
    observed: str | None

    def to_document(self) -> dict[str, Any]:
        document: dict[str, Any] = {"state": self.state}
        if self.reason is not None:
            document["reason"] = self.reason
        if self.observed is not None:
            document["observedContent"] = self.observed
        return document


def _bucket(cache: dict[str, Any], name: str) -> dict[Any, Any]:
    """One named per-call cache inside a read's shared cache, created on first use."""

    held = cache.get(name)
    if not isinstance(held, dict):
        held = {}
        cache[name] = held
    return held


def _anchor_observation(
    opened: OpenedCodeTree, path: str, anchor: Mapping[str, Any], cache: dict[str, Any]
) -> AnchorObservation:
    """Observe one recorded anchor at an already-opened code tree, once per anchor."""

    anchors = _bucket(cache, "anchors")
    key = (path, json.dumps(dict(anchor), sort_keys=True, separators=(",", ":")))
    if key in anchors:
        return anchors[key]
    entry = Entry("record", "realization", "", path, "", {"anchor": dict(anchor)})
    observed: EntryObservation = observe_entry(entry, opened)
    result = AnchorObservation(observed.state, observed.reason, observed.observed_content)
    anchors[key] = result
    return result


def _weaknesses(selection: ReaderSelection) -> list[WeaknessRecord]:
    """Every weakness record of the selection's tree that its own model reads, in ID order."""

    return _weaknesses_in(selection.index)


def _weaknesses_in(index: KnowledgeIndex) -> list[WeaknessRecord]:
    """Every weakness record of one index's tree that its own model reads, in ID order."""

    records = []
    for record in index.records_of_kind("weakness").value:
        try:
            records.append(WeaknessRecord.model_validate(record.document))
        except ValidationError:  # an unreadable record is the validator's finding, not a row
            continue
    return sorted(records, key=lambda one: one.id)


@dataclass(frozen=True)
class WeaknessRead:
    """What one weakness read asks beyond its selection: observation and its code scope."""

    observe: bool = True
    paths: tuple[str, ...] | None = None


@dataclass(frozen=True)
class DependentRead:
    """What one dependent read asks beyond its selection: scope, history walks, shared cache.

    ``code_path`` and ``stands_on_records`` are the union pre-filter ``dependent_list`` applies
    before evaluating a dependent. ``include_moving_commit`` and ``cache`` are what the state
    derivation consumes: the shared cache is one read's anchor, version, selected-commit and
    moving-commit answers, and ``False`` skips the moving-commit history walks.
    """

    code_path: tuple[str, ...] = ()
    stands_on_records: tuple[str, ...] = ()
    include_moving_commit: bool = True
    cache: dict[str, Any] | None = None


def weakness_list(
    selection: ReaderSelection,
    *,
    folder: str | None = None,
    kind: str | None = None,
    include_closed: bool = False,
    read: WeaknessRead | None = None,
) -> list[dict[str, Any]]:
    """The weaknesses of the tree: all, those under ``folder``, those of one ``kind``.

    Open ones unless ``include_closed``; a row names the id, the file, the kind, the sentence and
    the measurement, and the anchor's state at the selected code tree. ``read.paths`` keeps only
    the weaknesses anchored at one of those code paths, so a scoped read observes no unrelated
    anchor.
    """

    asked = read if read is not None else WeaknessRead()
    wanted_paths = (
        None if asked.paths is None else {normalize_repo_path(path) for path in asked.paths}
    )
    cache: dict[str, Any] = {}
    opened = open_code_tree(selection.code_tree) if asked.observe else None
    rows = []
    for record in _weaknesses(selection):
        if not include_closed and record.state != "open":
            continue
        path = record.anchor.path or ""
        if folder is not None and not (path == folder or path.startswith(f"{folder}/")):
            continue
        if kind is not None and record.kind != kind:
            continue
        if wanted_paths is not None and normalize_repo_path(path) not in wanted_paths:
            continue
        row: dict[str, Any] = {
            "id": record.id,
            "file": path,
            "kind": record.kind,
            "statement": record.statement,
            "state": record.state,
        }
        if record.measurement is not None:
            row["measurement"] = record.measurement.to_document()
        if record.closed is not None:
            row["closed"] = closure_document(selection, record)
        if opened is not None:
            row["anchorState"] = _anchor_observation(
                opened, path, record.anchor.to_document(), cache
            ).to_document()
        rows.append(row)
    return rows


def open_weakness_counts(selection: ReaderSelection) -> dict[str, int]:
    """How many open weaknesses each file carries: the one line a card's read names."""

    return open_weakness_counts_in(selection.index)


def open_weakness_counts_in(index: KnowledgeIndex) -> dict[str, int]:
    """How many open weaknesses each file of one index's tree carries; a file with none is absent.

    The card reader counts at the bound after-side index it already holds open, so the
    count is one function whichever reader asks.
    """

    counts: dict[str, int] = {}
    for record in _weaknesses_in(index):
        if record.state != "open" or record.anchor.path is None:
            continue
        counts[record.anchor.path] = counts.get(record.anchor.path, 0) + 1
    return counts


def _dependents(selection: ReaderSelection) -> list[DependentRecord]:
    records = []
    for record in selection.index.records_of_kind("dependent").value:
        try:
            records.append(DependentRecord.model_validate(record.document))
        except ValidationError:
            continue
    return sorted(records, key=lambda one: (one.document, one.id))


def dependent_state(
    selection: ReaderSelection,
    record: DependentRecord,
    *,
    code: Any = None,
    read: DependentRead | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """``(state, moved links)`` for one dependent at the selection's code tree (rule 3)."""

    def revision_of(record_id: str) -> int | None:
        found = selection.index.record(record_id).value
        return None if found is None else found.revision

    return dependent_movement(
        record,
        revision_of=revision_of,
        code=open_code_tree(selection.code_tree) if code is None else code,
        tree=selection.code_tree,
        read=read,
    )


@dataclass(frozen=True)
class _Observe:
    """What one dependent observation reads: the memory tree's revisions, the code tree, the cache."""

    revision_of: Callable[[str], int | None]
    code: Any
    tree: Any
    cache: dict[str, Any]
    confirmed_revision: str | None = None
    include_moving_commit: bool = True


def dependent_movement(
    record: DependentRecord,
    *,
    revision_of: Callable[[str], int | None],
    code: Any,
    tree: Any = None,
    read: DependentRead | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """``(state, moved links)`` for one dependent, over any memory tree's records and code tree.

    The same derivation serves a mounted read and a landing: a link has moved when its recorded
    value no longer stands where it was recorded (rule 3). Nothing is written.
    """

    asked = read if read is not None else DependentRead()
    confirmation = record.confirmed
    revision = confirmation.codeTree
    if revision is None and not confirmation.uncommitted:
        revision = confirmation.commit
    observe = _Observe(
        revision_of=revision_of,
        code=code,
        tree=tree,
        cache={} if asked.cache is None else asked.cache,
        confirmed_revision=revision,
        include_moving_commit=asked.include_moving_commit,
    )
    moved: list[dict[str, Any]] = []
    unverifiable: list[dict[str, Any]] = []
    for position, link in enumerate(record.stands_on, start=1):
        document = _moved_link(position, link, observe)
        if document is None:
            continue
        if document.get("state") == "unverifiable":
            unverifiable.append(document)
            continue
        moved.append(document)
    if moved:
        return ("stale", [*moved, *unverifiable])
    if unverifiable:
        return ("unverifiable", unverifiable)
    return ("current", [])


def _moving_commit(opened: Any, path: str, cache: dict[str, Any] | None = None) -> dict[str, Any]:
    """The commit that last changed ``path`` to the value this read observed.

    A stale row says what moved, not only which values differ: the link's movement is attributed
    to the code commit that made it -- including the commit that **deleted** the file, which is the
    movement a stale row most often has to explain. A hash is named only when that commit's recorded
    value at the path is the value the read observed (or the absence it observed); otherwise the
    change is uncommitted or comes from another line, and the row says so instead of guessing.

    ``cache`` is one read's shared cache: the answer for a path is read once per call, and the
    selected commit once per opened tree.
    """

    tree = getattr(opened, "tree", None)
    if tree is None:
        return {"movingCommitUnknown": "no code tree was resolved for this read"}
    known = _bucket(cache, "moving_commits") if cache is not None else None
    if known is not None and path in known:
        return known[path]
    result = _moving_commit_of(opened, tree, path, cache)
    if known is not None:
        known[path] = result
    return result


def _moving_commit_of(
    opened: Any, tree: Any, path: str, cache: dict[str, Any] | None
) -> dict[str, Any]:
    """Attribute one path's movement, reading its history without remembering the answer."""

    commit = _selected_commit_of(tree, cache)
    if commit is None:
        return {
            "movingCommitUnknown": "the selected tree has no verified committed origin: uncommitted or unpaired tree"
        }
    try:
        listed = run_git(
            tree.repository,
            ["log", "-1", "--format=%H", commit, "--", path],
            GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
        )
    except (OSError, subprocess.SubprocessError) as error:
        return {"movingCommitUnknown": f"the history could not be read ({type(error).__name__})"}
    commit = listed.stdout.strip()
    if listed.returncode != 0 or not commit:
        return {"movingCommitUnknown": f"no readable commit changed {path}"}
    return _movement_attribution(commit, path, opened, tree)


def _movement_attribution(commit: str, path: str, opened: Any, tree: Any) -> dict[str, Any]:
    """The newest commit's part in the movement, or why it cannot be called the mover."""

    observed = opened.files.get(path)
    recorded = _blob_at(tree.repository, commit, path)
    if observed is None and recorded is None:
        # The newest commit touching the path removed it: that deletion *is* the movement, and
        # saying "uncommitted or another line" would hide the one commit that explains it.
        return {"movedBy": commit, "movingCommit": commit, "movedByDeletion": True}
    if observed is None or recorded != observed:
        return {
            "movingCommitUnknown": (
                f"the observed value of {path} is not {commit}'s: the change is uncommitted or "
                "comes from another line"
            )
        }
    return {"movedBy": commit, "movingCommit": commit}


def _anchor_moving_commit(
    opened: Any, anchor: Any, cache: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The commit that last changed the *anchored content*, not the last commit on its path.

    A commit that edits an unrelated constant in the same file is not the commit that moved an
    anchor whose bytes it left alone. So the attribution walks the path's commits newest-first and
    names the newest one whose anchored content differs from its parent's while matching what this
    read observes. Nothing is named when that transition cannot be found.
    """

    if anchor.path is None:
        return {"movingCommitUnknown": "the anchor names no file"}
    origin = _selected_commit_of(opened.tree, cache)
    if origin is None:
        return {
            "movingCommitUnknown": "the selected tree has no verified committed origin: uncommitted or unpaired tree"
        }
    target = _anchor_at(opened, anchor, opened.tree.tree, selected_commit=origin)
    if target.state == "unverifiable":
        return {"movingCommitUnknown": f"the anchored content of {anchor.path} could not be read"}
    for commit, parent in _path_commits(opened.tree.repository, origin, anchor.path):
        here = _anchor_at(opened, anchor, commit, selected_commit=origin)
        if here.state == "unverifiable" or here.observed_content != target.observed_content:
            continue
        before = (
            None if parent is None else _anchor_at(opened, anchor, parent, selected_commit=origin)
        )
        if before is not None and before.state == "unverifiable":
            return {"movingCommitUnknown": "the parent anchor could not be observed"}
        if (before is None and target.observed_content is not None) or (
            before is not None and before.observed_content != target.observed_content
        ):
            attribution: dict[str, Any] = {"movedBy": commit, "movingCommit": commit}
            if target.observed_content is None:
                attribution["movedByDeletion"] = True
            return attribution
    return {
        "movingCommitUnknown": (
            f"no commit on {anchor.path} changed the anchored content from what this read "
            "observes: the change is uncommitted or comes from another line"
        )
    }


def _anchor_at(
    opened: Any, anchor: Any, revision: str, *, selected_commit: str | None = None
) -> EntryObservation:
    """Observe an anchor without treating an unreadable snapshot as an absent symbol.

    The read's own tree is already open: a revision equal to its tree, or to the commit that
    carries that exact tree, is observed through that handle rather than opened again, so
    full-mode attribution never re-opens ``selection.code_tree``.
    """

    entry = Entry("", "realization", "", anchor.path or "", "", {"anchor": anchor.to_document()})
    if revision == opened.tree.tree or (
        selected_commit is not None and revision == selected_commit
    ):
        return observe_entry(entry, opened)
    return observe_entry(entry, open_code_tree(CodeTree(opened.tree.repository, revision)))


def _selected_commit(tree: CodeTree) -> str | None:
    """Use the selected commit, or HEAD only when its entire tree is the selected tree.

    A captured dirty tree has no committed origin. A historical tree without its commit also
    carries insufficient provenance; neither is attributed using later history at HEAD.
    """

    try:
        exact = run_git(
            tree.repository,
            ["rev-parse", "--verify", "--quiet", f"{tree.tree}^{{commit}}"],
            GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
        )
        if exact.returncode == 0:
            return exact.stdout.strip()
        head = run_git(
            tree.repository,
            ["rev-parse", "HEAD", "HEAD^{tree}"],
            GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    values = head.stdout.splitlines()
    return (
        values[0] if head.returncode == 0 and len(values) == 2 and values[1] == tree.tree else None
    )


def _selected_commit_of(tree: CodeTree, cache: dict[str, Any] | None = None) -> str | None:
    """The selected commit of one opened tree, read at most once per call."""

    if cache is None:
        return _selected_commit(tree)
    commits = _bucket(cache, "selected_commits")
    key = (str(tree.repository), tree.tree, str(tree.object_directory))
    if key not in commits:
        commits[key] = _selected_commit(tree)
    return commits[key]


def _path_commits(
    repository: Path, revision: str, path: str, limit: int = 100
) -> list[tuple[str, str | None]]:
    """The path's commits newest-first as ``(commit, parent)``, bounded."""

    try:
        done = run_git(
            repository,
            ["log", f"-n{limit}", "--format=%H %P", revision, "--", path],
            GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if done.returncode != 0:
        return []
    commits: list[tuple[str, str | None]] = []
    for line in done.stdout.splitlines():
        parts = line.split()
        if parts:
            commits.append((parts[0], parts[1] if len(parts) > 1 else None))
    return commits


def _blob_at(repository: Path, commit: str, path: str) -> str | None:
    """The blob a commit records at ``path``, or ``None`` when it cannot be read."""

    try:
        result = run_git(
            repository,
            ["rev-parse", "--verify", "--quiet", f"{commit}:{path}"],
            GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    shown = result.stdout.strip()
    return shown if result.returncode == 0 and shown else None


def _moved_link(
    position: int,
    link: Any,
    observe: _Observe,
) -> dict[str, Any] | None:
    """One link's movement at the read's tree, or ``None`` when it still stands as recorded."""

    where = {"position": position, "kind": link.kind}
    if link.kind == "record":
        return _record_link_movement(where, link, observe.revision_of)
    if observe.code.problem is not None:
        return {**where, "state": "unverifiable", "reason": observe.code.problem}
    if link.kind == "file":
        moved = _file_link_moved(observe.code, where, link, observe)
        if moved is None or not observe.include_moving_commit:
            return moved
        return {**moved, **_moving_commit(observe.code, link.path, cache=observe.cache)}
    moved = _anchor_link_moved(observe.code, where, link, observe.cache)
    if moved is None or moved.get("state") != "stale" or not observe.include_moving_commit:
        return moved
    return {**moved, **_anchor_moving_commit(observe.code, link.anchor, cache=observe.cache)}


def _record_link_movement(
    where: dict[str, Any], link: Any, revision_of: Callable[[str], int | None]
) -> dict[str, Any] | None:
    """One record link's movement, naming that a memory commit made the change."""

    moved = _record_link_moved(where, link, revision_of)
    if moved is None:
        return None
    return {
        **moved,
        "movingCommitUnknown": (
            "a record link moves when the named record's revision changes; that change is a "
            "memory commit, not a code commit"
        ),
    }


def _record_link_moved(
    where: dict[str, Any], link: Any, revision_of: Callable[[str], int | None]
) -> dict[str, Any] | None:
    """A record link stands while the stored revision is the recorded one."""

    revision = revision_of(link.id)
    if revision is None:
        return {**where, "state": "stale", "reason": f"{MISSING_RECORD_PREFIX}{link.id}"}
    if revision != link.revision:
        return {
            **where,
            "id": link.id,
            "state": "stale",
            "recordedRevision": link.revision,
            "revision": revision,
        }
    return None


def _differs_only_by_the_product_version(
    code: OpenedCodeTree,
    old_blob: str,
    new_blob: str,
    old_version: str | None,
    cache: dict[str, Any] | None = None,
) -> bool:
    """True when the two blobs differ only where the product's own version number stands.

    The exact old and new identities come from package metadata at the confirmation and selected
    trees. Each occurrence may stay unchanged or replace the old identity with the new one; every
    other byte must stay unchanged. Complete version tokens include epochs and release suffixes,
    so an owned version inside a different version is no exception. A leading v stays unchanged.
    Missing provenance excuses no changed blob.
    """

    trees = getattr(code, "trees", None)
    if old_blob == new_blob or trees is None or not old_version:
        return False
    version = _product_version_of(code, None, cache)
    if not version:
        return False
    try:
        old = trees._blob(old_blob).decode("utf-8")
        new = trees._blob(new_blob).decode("utf-8")
    except (subprocess.SubprocessError, OSError, UnicodeDecodeError, ValueError):
        return False
    pattern = re.compile(
        rf"(?<![\d.])(?:{VERSION_PATTERN})(?![0-9A-Za-z+_!-]|\.[0-9A-Za-z])",
        re.VERBOSE | re.IGNORECASE,
    )
    replacements = {prefix + old_version: prefix + version for prefix in ("", "v", "V")}
    old_matches = list(pattern.finditer(old))
    new_matches = list(pattern.finditer(new))
    if len(old_matches) != len(new_matches):
        return False
    old_end = new_end = 0
    for before, after in zip(old_matches, new_matches, strict=True):
        if old[old_end : before.start()] != new[new_end : after.start()] or (
            before.group() != after.group() and replacements.get(before.group()) != after.group()
        ):
            return False
        old_end, new_end = before.end(), after.end()
    return old[old_end:] == new[new_end:]


def _product_version(code: OpenedCodeTree, revision: str | None = None) -> str | None:
    """Read project.version at the selected tree or one exact confirmation revision."""

    blob = code.files.get(PRODUCT_VERSION_FILE)
    trees = getattr(code, "trees", None)
    if revision is not None:
        selected_tree = getattr(code, "tree", None)
        if selected_tree is None:
            return None
        blob = _blob_at(selected_tree.repository, revision, PRODUCT_VERSION_FILE)
    if blob is None or trees is None:
        return None
    try:
        text = trees._blob(blob).decode("utf-8")
        project = tomllib.loads(text).get("project")
    except (subprocess.SubprocessError, OSError, UnicodeDecodeError, ValueError):
        return None
    version = project.get("version") if isinstance(project, dict) else None
    return version if isinstance(version, str) and version else None


def _product_version_of(
    code: OpenedCodeTree, revision: str | None, cache: dict[str, Any] | None
) -> str | None:
    """The product version at one revision, read once per call for the same revision."""

    if cache is None:
        return _product_version(code, revision)
    versions = _bucket(cache, "versions")
    key = revision if revision is not None else "<selected>"
    if key not in versions:
        versions[key] = _product_version(code, revision)
    return versions[key]


def _confirmed_version(observe: _Observe) -> str | None:
    """The confirmed product version, read only when a changed file blob is compared.

    No confirmation revision means no confirmed version: ``None`` stays the absence of
    provenance and is never resolved as the selected tree's version (INV-VBGXFE).
    """

    if observe.confirmed_revision is None:
        return None
    return _product_version_of(observe.code, observe.confirmed_revision, observe.cache)


def _file_link_moved(
    code: OpenedCodeTree,
    where: dict[str, Any],
    link: DependentFileLink,
    observe: _Observe,
) -> dict[str, Any] | None:
    """A whole-file link stands while the path's blob is the recorded blob.

    A pure substitution of the product's confirmed version with its selected version preserves
    the link. Every other changed byte counts, including a changed dependency version.
    """

    observed = code.files.get(link.path)
    if observed is None:
        return {**where, "path": link.path, "state": "stale", "reason": FILE_GONE_REASON}
    if observed == link.blob:
        return None
    if _differs_only_by_the_product_version(
        code, link.blob, observed, _confirmed_version(observe), observe.cache
    ):
        return None
    return {
        **where,
        "path": link.path,
        "state": "stale",
        "recordedBlob": link.blob,
        "observedBlob": observed,
    }


def _anchor_link_moved(
    opened: OpenedCodeTree, where: dict[str, Any], link: Any, cache: dict[str, Any]
) -> dict[str, Any] | None:
    """An anchor link stands while its recorded content stands at the anchor."""

    anchor = link.anchor
    if anchor.path is None:  # the model refuses this; kept so a hand-edited file cannot crash
        return {**where, "state": "unverifiable", "reason": "the anchor names no file"}
    observed = _anchor_observation(opened, anchor.path, anchor.to_document(), cache)
    if observed.state == "unverifiable":
        return {**where, "path": anchor.path, "state": "unverifiable", "reason": observed.reason}
    if observed.state == "current":
        return None
    return {
        **where,
        "path": anchor.path,
        "state": "stale",
        "reason": observed.reason,
        "recordedContent": anchor.content,
        "observedContent": observed.observed,
    }


def dependent_list(
    selection: ReaderSelection,
    *,
    folder: str | None = None,
    stale_only: bool = False,
    stands_on: str | None = None,
    read: DependentRead | None = None,
) -> list[dict[str, Any]]:
    """The dependents of the tree: all, under a folder of documents, the stale ones, or those
    that stand on a file of the code or on a named record.

    ``stands_on`` names a code path: the row is kept when one of its links sits in that file (an
    anchor link in it, a whole-file link to it, or ``read.code_path`` naming it). ``read`` carries
    the rest: a code-path set and record IDs applied as one union pre-filter before any dependent
    is evaluated, the moving-commit choice, and the shared per-call cache.
    """

    asked = read if read is not None else DependentRead()
    wanted = {stands_on} if stands_on is not None else set(asked.code_path)
    wanted_records = set(asked.stands_on_records)
    opened_code = open_code_tree(selection.code_tree)
    code_files = opened_code_files(opened_code)
    cache: dict[str, Any] = {} if asked.cache is None else asked.cache
    state_read = DependentRead(include_moving_commit=asked.include_moving_commit, cache=cache)
    task_facts: dict[str, TaskFact] | None = None
    current_leaf: str | None = None
    leaf_resolved = False
    rows: list[dict[str, Any]] = []
    for record in _dependents(selection):
        if folder is not None and not record.document.startswith(f"{folder.rstrip('/')}/"):
            continue
        if (wanted or wanted_records) and not _stands_on_scope(record, wanted, wanted_records):
            continue
        base_state, moved = dependent_state(selection, record, code=opened_code, read=state_read)
        if record.deferrals:
            if task_facts is None:
                task_facts = load_task_facts(selection.coordination_root)
            if not leaf_resolved:
                current_leaf = infer_reading_leaf(selection)
                leaf_resolved = True
        deferrals = derive_deferrals(
            record,
            code_files=code_files,
            task_facts=task_facts or {},
            current_leaf=current_leaf,
        )
        state = "deferred" if deferrals else base_state
        # L52-R8: deferred documents stay visible in staleOnly reads under their own state.
        if stale_only and state not in ("stale", "deferred"):
            continue
        row: dict[str, Any] = {
            "id": record.id,
            "document": record.document,
            "state": state,
            "confirmed": record.confirmed.to_document(),
            "revision": record.revision,
        }
        if deferrals:
            row["deferred"] = True
            row["deferrals"] = deferrals
            row["stalenessState"] = base_state
        if moved:
            row["movedLinks"] = moved
        rows.append(row)
    return rows


def dependent_detail(selection: ReaderSelection, record: DependentRecord) -> dict[str, Any]:
    """Derived state, open deferrals and moved links of one dependent for ``record_view``."""

    opened_code = open_code_tree(selection.code_tree)
    base_state, moved = dependent_state(selection, record, code=opened_code)
    task_facts = load_task_facts(selection.coordination_root) if record.deferrals else {}
    current_leaf = infer_reading_leaf(selection) if record.deferrals else None
    deferrals = derive_deferrals(
        record,
        code_files=opened_code_files(opened_code),
        task_facts=task_facts,
        current_leaf=current_leaf,
    )
    detail: dict[str, Any] = {
        "document": record.document,
        "state": "deferred" if deferrals else base_state,
        "deferred": bool(deferrals),
    }
    if deferrals:
        detail["deferrals"] = deferrals
        detail["stalenessState"] = base_state
    if moved:
        detail["movedLinks"] = moved
    return detail


def _stands_on_scope(record: DependentRecord, paths: set[str], record_ids: set[str]) -> bool:
    """Whether one dependent stands on any named code path or record ID."""

    for link in record.stands_on:
        if link.kind == "anchor" and link.anchor.path in paths:
            return True
        if link.kind == "file" and link.path in paths:
            return True
        if link.kind == "record" and link.id in record_ids:
            return True
    return False


def dependent_counts(selection: ReaderSelection) -> dict[str, int]:
    """How many documents stand on each code file: the one line a card's read names."""

    counts: dict[str, int] = {}
    for record in _dependents(selection):
        for path in _standing_paths(record):
            counts[path] = counts.get(path, 0) + 1
    return counts


def _standing_paths(record: DependentRecord) -> set[str]:
    found: set[str] = set()
    for link in record.stands_on:
        if link.kind == "anchor" and link.anchor.path is not None:
            found.add(link.anchor.path)
        elif link.kind == "file":
            found.add(link.path)
    return found


def dependent_state_at(selection: ReaderSelection, record_id: str) -> str | None:
    """The derived state of one dependent by id, or ``None`` when the tree holds none."""

    found = selection.index.record(record_id).value
    if found is None or found.kind != "dependent":
        return None
    try:
        record = DependentRecord.model_validate(found.document)
    except ValidationError:
        return "unverifiable"
    if record.deferrals:
        return "deferred"
    try:
        state, _moved = dependent_state(selection, record)
    except (*READ_FAILURES, ValueError) as error:
        return f"unverifiable: {error}"
    return state
