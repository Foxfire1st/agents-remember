"""Read the content a memory review passed by record identity, independent of its slug.

A review fact names the immutable tree the reviewer read. The proof holds when the record's blob in
that tree carries exactly the revision and meaning being credited, so the build asks the repository
for one tree's record blobs and parses the ones it needs.

**One exchange, not one process per proof.** A build's proofs name many trees and a thousand-odd
blobs; resolving them one ``git cat-file blob`` at a time costs a process each. The caller that knows
which proofs it will need says so up front (:class:`ReviewContentRequest`), every named tree is listed
once, and every named blob is read in one ``cat-file --batch``. A proof the caller did not name still
resolves through the single-blob read, so the answers never depend on the hint.

**The same answers.** A blob the repository no longer holds is not a proof (``None``), a blob that
does not parse as a record of its directory is not a proof, and a record whose ID differs from the
requested one is skipped -- exactly the answers the per-blob reads gave.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from agents_remember.kernel.git_command import (
    GitRunnerOptions,
    read_git_blobs_if_present,
    run_git,
    run_git_bytes,
)
from agents_remember.kernel.git_preparation import GitPreparationError
from agents_remember.models.knowledge_files.documents import (
    KNOWLEDGE_ROOT,
    RECORD_DIRECTORIES,
    parse_document_text,
    split_record_filename,
)
from agents_remember.models.knowledge_files.history_product import stored_record_content_digest
from agents_remember.models.knowledge_files.record_state import ReviewContentMatch
from agents_remember.models.knowledge_files.records import RECORD_MODELS

_DIRECTORY_MODELS = {
    directory: RECORD_MODELS[kind] for kind, directory in RECORD_DIRECTORIES.items()
}
_RECORD_TYPES = tuple(RECORD_MODELS.values())
_RECORD_ROOTS = tuple(f"{KNOWLEDGE_ROOT}/{directory}" for directory in _DIRECTORY_MODELS)

# One record read: its blob's directory, its ID, revision and exact-content digest.
_RecordContent = tuple[str, int, str] | None
# One proof a caller knows it will need: the reviewed tree and the record it credits.
ReviewContentRequest = tuple[str, str]


class ReviewedContent:
    """One repository's proof reads: each tree listed once, each blob read once, in batches."""

    def __init__(self, repository: Path) -> None:
        self.repository = repository
        self._trees: dict[str, dict[str, list[tuple[str, str]]]] = {}
        self._contents: dict[tuple[str, str], _RecordContent] = {}
        self._verified: set[str] | None = None

    def __call__(self, tree: str, record: str, revision: int, digest: str) -> bool | None:
        """Whether the tree proves exactly this revision and content, or ``None`` when it cannot."""

        observed: set[tuple[int, str]] = set()
        for blob in self._tree(tree).get(record, ()):
            content = self._content(*blob)
            if content is None or content[0] != record:
                continue
            observed.add(content[1:])
        return observed == {(revision, digest)} if observed else None

    def prefetch(self, requests: Iterable[ReviewContentRequest]) -> None:
        """Read every blob these (tree, record) pairs name in one exchange; failure leaves the lazy path."""

        trees = {tree for tree, _record in requests}
        self._verified = _verified_trees(self.repository, trees)
        pairs: dict[tuple[str, str], None] = {}
        for tree, record in requests:
            for blob in self._tree(tree).get(record, ()):
                pairs[blob] = None
        missing = [blob for blob in pairs if blob not in self._contents]
        if not missing:
            return
        try:
            bodies = read_git_blobs_if_present(
                self.repository, {object_id for _directory, object_id in missing}
            )
        except (GitPreparationError, OSError):
            return
        for directory, object_id in missing:
            self._contents[(directory, object_id)] = _parsed(directory, bodies.get(object_id))

    def _tree(self, tree: str) -> dict[str, list[tuple[str, str]]]:
        """The canonical record locations of one immutable tree, by their stable IDs, read once."""

        if tree not in self._trees:
            verified = self._verified is not None and tree in self._verified
            self._trees[tree] = _reviewed_records(self.repository, tree, verified=verified)
        return self._trees[tree]

    def _content(self, directory: str, object_id: str) -> _RecordContent:
        """One blob's record identity, or ``None`` when it is missing or not a record there."""

        if (directory, object_id) not in self._contents:
            self._contents[(directory, object_id)] = _parsed(
                directory, _read_blob(self.repository, object_id)
            )
        return self._contents[(directory, object_id)]


def reviewed_content(
    repository: Path, requests: Iterable[ReviewContentRequest] = ()
) -> ReviewContentMatch:
    """Check facts against exact original Git blobs, reading the named proofs in one batch."""

    content = ReviewedContent(repository)
    content.prefetch(requests)
    return content


def _verified_trees(repository: Path, trees: Iterable[str]) -> set[str]:
    """Which of these names a tree this repository holds: one ``cat-file --batch-check`` for all.

    A fact records the exact tree it reviewed. The check keeps a fact that names a commit, a blob or
    a ref from being read as that tree; asking for all of them at once is one process, not one each.
    """

    requested = sorted(set(trees))
    if not requested:
        return set()
    result = run_git(
        repository,
        ["--no-replace-objects", "cat-file", "--batch-check"],
        GitRunnerOptions(input_text="".join(f"{tree}^{{tree}}\n" for tree in requested)),
    )
    if result.returncode != 0:
        return set()
    verified: set[str] = set()
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) == 3 and fields[1] == "tree" and fields[0] in requested:
            verified.add(fields[0])
    return verified


def _reviewed_records(
    repository: Path, tree: str, *, verified: bool = False
) -> dict[str, list[tuple[str, str]]]:
    """Index the canonical record locations of an immutable tree by their stable IDs."""

    if not verified:
        resolved = run_git(repository, ["--no-replace-objects", "rev-parse", f"{tree}^{{tree}}"])
        if resolved.returncode != 0 or resolved.stdout.strip() != tree:
            return {}
    listed = run_git_bytes(
        repository,
        ["--no-replace-objects", "ls-tree", "-r", "-z", "--full-tree", tree, "--", *_RECORD_ROOTS],
    )
    if listed.returncode != 0:
        return {}
    records: dict[str, list[tuple[str, str]]] = {}
    for entry in listed.stdout.split(b"\0"):
        if location := _record_location(entry):
            record, directory, object_id = location
            records.setdefault(record, []).append((directory, object_id))
    return records


def _record_location(entry: bytes) -> tuple[str, str, str] | None:
    metadata, _, raw_path = entry.partition(b"\t")
    path = raw_path.decode("utf-8", "surrogateescape").split("/")
    if len(path) != 3 or path[1] not in _DIRECTORY_MODELS or not path[2].endswith(".json"):
        return None
    mode, kind, object_id = metadata.decode("ascii").split()
    if mode not in ("100644", "100755") or kind != "blob":
        return None
    try:
        record, _, _ = split_record_filename(path[2])
    except ValueError:
        return None
    return record, path[1], object_id


def _read_blob(repository: Path, object_id: str) -> bytes | None:
    """One blob's exact bytes, or ``None`` for an object this repository cannot read."""

    result = run_git_bytes(repository, ["--no-replace-objects", "cat-file", "blob", object_id])
    return None if result.returncode else result.stdout


def _parsed(directory: str, data: bytes | None) -> _RecordContent:
    """A blob's ID, revision and content digest when it parses as that directory's record kind."""

    if data is None:
        return None
    try:
        record = parse_document_text(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(record, _RECORD_TYPES):
        return None
    if not isinstance(record, _DIRECTORY_MODELS[directory]):
        return None
    return record.id, record.revision, stored_record_content_digest(record)
