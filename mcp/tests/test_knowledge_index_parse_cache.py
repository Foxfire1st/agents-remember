"""The parse store: a one-document tree diff parses one document (LRL-R06).

Every case here protects a distinct operation of the store: reuse across a one-document diff, the
key's own no-staleness (a changed blob, a moved path, a parser-version bump), the refusal to trust
a corrupt or foreign entry, the fallback to parsing when the store cannot open, and the bound.
The batched proof reads are checked against the per-proof answers on the same fixture.
"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
from pathlib import Path
from typing import Any

import apsw
import pytest
from agents_remember.kernel.git_blob_frames import read_blob_frames_if_present
from agents_remember.memory import reviewed_content as reviewed_content_module
from agents_remember.memory.knowledge_index import parse_cache
from agents_remember.memory.knowledge_index.build import build_index, parse_tree, record_standings
from agents_remember.memory.knowledge_index.parse_cache import ParseCache
from agents_remember.memory.knowledge_index.record_standing import RecordStanding
from agents_remember.memory.knowledge_index.tree import MemoryTreeSnapshot, git_tree_snapshot
from agents_remember.memory.reviewed_content import ReviewedContent
from agents_remember.models.knowledge_files.history_product import stored_record_content_digest
from agents_remember.models.knowledge_files.record_state import RevisionStates
from agents_remember.models.knowledge_files.records import RECORD_MODELS
from knowledge_index_test_support import commit_all, git, init_repository, write_review_tree
from knowledge_review_fact_test_support import history_document, review_fact, stamp, written

INVARIANT = "knowledge/invariants/INV-RVW001-unchanged-realization-context.json"
SIBLING = "knowledge/invariants/INV-SBX002-family-context-source.json"


def _documents(snapshot: MemoryTreeSnapshot) -> int:
    """Every file the build parses: its JSON documents, never the prose companions."""

    return sum(1 for path in snapshot.files if not path.endswith(".md"))


def _mktree(memory: Path, listing: str) -> str:
    """One tree object from a ``git mktree`` listing, accepting entries the repository lacks."""

    return subprocess.run(
        ["git", "-C", str(memory), "mktree", "--missing"],
        input=listing,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _rows(path: Path) -> dict[str, str]:
    """Every ``ix_`` table's rows, hashed: the index content apart from its volatile metadata."""

    connection = apsw.Connection(str(path), flags=apsw.SQLITE_OPEN_READONLY)
    try:
        names = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'ix_%' "
                "AND name != 'ix_meta' ORDER BY name"
            )
        ]
        return {
            name: hashlib.sha256(
                "\n".join(sorted(map(repr, connection.execute(f"SELECT * FROM {name}")))).encode()
            ).hexdigest()
            for name in names
        }
    finally:
        connection.close()


def _build(
    root: Path, snapshot: MemoryTreeSnapshot, store: ParseCache | None = None
) -> tuple[dict[str, Any], Path]:
    destination = root / "index.sqlite"
    destination.unlink(missing_ok=True)
    report = (
        build_index(snapshot, destination)
        if store is None
        else build_index(snapshot, destination, parse_cache=store)
    )
    return {
        "hits": getattr(report, "parse_hits", 0),
        "misses": getattr(report, "parse_misses", 0),
    }, destination


def _two_documents_apart(tmp_path: Path) -> tuple[Path, str, str]:
    """A memory repository, and the commits before and after one document's edit."""

    memory = tmp_path / "memory"
    init_repository(memory)
    write_review_tree(memory)
    before = commit_all(memory, "the tree before the edit")
    target = memory / INVARIANT
    document = json.loads(target.read_bytes())
    document["statement"] = "A comparison shows unchanged realizations beside changed ones, again."
    target.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    after = commit_all(memory, "one document edited")
    return memory, before, after


def _store(root: Path, **options: Any) -> ParseCache:
    store = ParseCache(root / "cache", **options)
    return store


def test_a_one_document_diff_parses_only_the_document_that_changed(tmp_path: Path) -> None:
    memory, before, after = _two_documents_apart(tmp_path)
    base = git_tree_snapshot(memory, before)
    candidate = git_tree_snapshot(memory, after)
    documents = _documents(base)
    assert documents == _documents(candidate)

    store = _store(tmp_path)
    warming, _ = _build(tmp_path, base, store)
    store.close()
    assert warming == {"hits": 0, "misses": documents}

    store = _store(tmp_path)
    cached, cached_path = _build(tmp_path, candidate, store)
    store.close()
    assert cached == {"hits": documents - 1, "misses": 1}

    plain, plain_path = _build(tmp_path, candidate)
    assert plain == {"hits": 0, "misses": 0}
    assert _rows(cached_path) == _rows(plain_path)


def test_a_changed_blob_and_a_moved_path_both_reparse(tmp_path: Path) -> None:
    memory = tmp_path / "memory"
    init_repository(memory)
    write_review_tree(memory)
    first = commit_all(memory, "the first tree")
    store = _store(tmp_path)
    _build(tmp_path, git_tree_snapshot(memory, first), store)
    store.close()

    # The same path with new bytes: a new blob, so the store holds nothing for it.
    target = memory / INVARIANT
    document = json.loads(target.read_bytes())
    document["applicability"] = "Every review comparison, edited."
    target.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    edited = commit_all(memory, "the statement edited")
    store = _store(tmp_path)
    changed, _ = _build(tmp_path, git_tree_snapshot(memory, edited), store)
    store.close()
    assert changed["misses"] == 1

    # The same bytes at a new path: the parsed record carries its path, so a move reparses.
    git(
        memory,
        "mv",
        SIBLING,
        SIBLING.replace("family-context-source", "family-context-source-moved"),
    )
    moved = commit_all(memory, "the sibling moved")
    store = _store(tmp_path)
    relocation, _ = _build(tmp_path, git_tree_snapshot(memory, moved), store)
    store.close()
    assert relocation["misses"] == 1  # the moved document alone: its path is part of its key


def test_a_parser_version_bump_invalidates_every_entry(tmp_path: Path) -> None:
    memory = tmp_path / "memory"
    init_repository(memory)
    write_review_tree(memory)
    revision = commit_all(memory, "the tree")
    snapshot = git_tree_snapshot(memory, revision)
    documents = _documents(snapshot)

    store = _store(tmp_path, version=1)
    _build(tmp_path, snapshot, store)
    store.close()

    store = _store(tmp_path, version=2)
    bumped, bumped_path = _build(tmp_path, snapshot, store)
    store.close()
    assert bumped == {"hits": 0, "misses": documents}
    _, plain_path = _build(tmp_path, snapshot)
    assert _rows(bumped_path) == _rows(plain_path)


@pytest.mark.parametrize("damage", ["payload", "fields", "digest"])
def test_a_corrupt_or_foreign_entry_is_ignored_and_the_document_reparsed(
    tmp_path: Path, damage: str
) -> None:
    memory = tmp_path / "memory"
    init_repository(memory)
    write_review_tree(memory)
    revision = commit_all(memory, "the tree")
    snapshot = git_tree_snapshot(memory, revision)
    documents = _documents(snapshot)

    store = _store(tmp_path)
    _build(tmp_path, snapshot, store)
    store.close()

    connection = apsw.Connection(str(tmp_path / "cache" / parse_cache.STORE_NAME))
    try:
        if damage == "payload":
            connection.execute(
                "UPDATE pc_document SET document=? WHERE path=?", (b"not a stored model", INVARIANT)
            )
        elif damage == "fields":
            connection.execute("UPDATE pc_document SET fields=? WHERE path=?", ("id", INVARIANT))
        else:
            connection.execute(
                "UPDATE pc_document SET bytes=? WHERE path=?",
                (hashlib.sha256(b"another document").hexdigest(), INVARIANT),
            )
    finally:
        connection.close()

    store = _store(tmp_path)
    repaired, repaired_path = _build(tmp_path, snapshot, store)
    store.close()
    assert repaired == {"hits": documents - 1, "misses": 1}
    _, plain_path = _build(tmp_path, snapshot)
    assert _rows(repaired_path) == _rows(plain_path)


def test_a_store_that_cannot_open_falls_back_to_parsing(tmp_path: Path) -> None:
    memory = tmp_path / "memory"
    init_repository(memory)
    write_review_tree(memory)
    snapshot = git_tree_snapshot(memory, commit_all(memory, "the tree"))
    (tmp_path / "cache" / parse_cache.STORE_NAME).mkdir(parents=True)

    store = _store(tmp_path)
    assert store.hits == store.misses == 0
    fallback, fallback_path = _build(tmp_path, snapshot, store)
    store.close()
    # A store that cannot open answers no hit; every document is parsed, and the index is the same.
    assert fallback == {"hits": 0, "misses": _documents(snapshot)}
    _, plain_path = _build(tmp_path, snapshot)
    assert _rows(fallback_path) == _rows(plain_path)


def test_the_store_evicts_down_to_its_bound(tmp_path: Path) -> None:
    memory = tmp_path / "memory"
    init_repository(memory)
    write_review_tree(memory)
    snapshot = git_tree_snapshot(memory, commit_all(memory, "the tree"))
    documents = _documents(snapshot)

    store = _store(tmp_path)
    _build(tmp_path, snapshot, store)
    retained = store.retained_bytes
    store.close()
    assert retained > 0

    # Reopening with room for a few documents' entries leaves the store inside that bound.
    entry = retained // 3
    small = _store(tmp_path, max_bytes=entry)
    try:
        assert 0 < small.retained_bytes <= entry
        bounded, _ = _build(tmp_path, snapshot, small)
        assert 0 < small.retained_bytes <= entry
    finally:
        small.close()
    assert bounded["hits"] < documents


def _reviewed_tree(tmp_path: Path) -> tuple[Path, str, str, str]:
    """A memory repository whose closed history credits the record at a real reviewed tree.

    The reviewed tree is the first commit's tree (the record alone); the second commit adds the
    closed history file that names it, which is the only order a fact naming its own tree can exist
    in. A fact records the tree, not the commit.
    """

    memory = tmp_path / "memory"
    init_repository(memory)
    write_review_tree(memory)
    known = _invariant_record()
    (memory / INVARIANT).write_text(json.dumps(known, indent=2) + "\n", encoding="utf-8")
    path, document = history_document("260928-MIK-L23")
    (memory / path).parent.mkdir(parents=True, exist_ok=True)
    (memory / path).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    commit = commit_all(memory, "the record alone, as reviewed")
    reviewed = git(memory, "rev-parse", f"{commit}^{{tree}}")
    record = RECORD_MODELS["invariant"].model_validate(known)
    path, document = history_document(
        "260928-MIK-L23",
        written_rows=(written(record.id, record.revision, "260928-MIK-L23"),),
        review={**review_fact("260928-MIK-L23"), "tree": reviewed},
    )
    (memory / path).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    commit_all(memory, "the closed history that credits it")
    return memory, reviewed, record.id, stored_record_content_digest(record)


def _invariant_record() -> dict[str, Any]:
    """The fixture invariant, read back from a written tree."""

    return {
        "schema": "ar-invariant/v1",
        "id": "INV-RVW001",
        "origin": {"task": "260928-MIK", "leaf": "260928-MIK-L23"},
        "revision": 1,
        "status": "accepted",
        "statement": "A comparison shows unchanged realizations beside changed ones.",
        "applicability": "Every review comparison.",
        "conditions": [],
        "exclusions": [],
        "supersedes": [],
        "admission": "legacy-unassessed",
        "writer": stamp("260928-MIK-L23"),
    }


def _standings(snapshot: MemoryTreeSnapshot, matcher: Any) -> dict[str, RecordStanding]:
    parsed = parse_tree(snapshot)
    states = RevisionStates.of(parsed.history_files.values(), parsed.converted_reviews)
    states.review_content_matches = matcher
    return record_standings(parsed, states)


def test_the_batched_proof_reads_answer_exactly_as_the_per_proof_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory, reviewed, record, digest = _reviewed_tree(tmp_path)
    snapshot = git_tree_snapshot(memory, "HEAD")
    calls: list[str] = []
    for name in ("run_git", "run_git_bytes", "read_git_blobs_if_present"):
        original = getattr(reviewed_content_module, name)

        def counting(
            *args: Any, _original: Any = original, _name: str = name, **kwargs: Any
        ) -> Any:
            calls.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(reviewed_content_module, name, counting)

    lazy = ReviewedContent(memory)
    assert lazy(reviewed, record, 1, digest) is True

    prefetched = ReviewedContent(memory)
    prefetched.prefetch([(reviewed, record)])
    calls.clear()
    assert prefetched(reviewed, record, 1, digest) is True
    assert calls == [], "every proof the caller named was read in the prefetch exchange"

    assert _standings(snapshot, lazy) == _standings(snapshot, prefetched)

    # A proof the caller did not name resolves through the single read, never a different answer.
    unnamed = ReviewedContent(memory)
    unnamed.prefetch([])
    assert unnamed(reviewed, record, 1, digest) is True
    assert calls, "the unnamed proof was read when it was asked for"


def test_an_unknown_record_id_is_no_proof_in_either_reader(tmp_path: Path) -> None:
    memory, reviewed, record, digest = _reviewed_tree(tmp_path)
    lazy = ReviewedContent(memory)
    prefetched = ReviewedContent(memory)
    prefetched.prefetch([(reviewed, record)])
    absent = "sha256:" + "0" * 64
    assert lazy(reviewed, absent, 1, digest) is None
    assert prefetched(reviewed, absent, 1, digest) is None
    assert lazy(reviewed, record, 2, digest) is False
    assert prefetched(reviewed, record, 2, digest) is False


def test_a_missing_blob_is_no_proof_in_either_reader(tmp_path: Path) -> None:
    """A tree may name a blob the repository no longer holds; the batch answers that object absent.

    The single-blob read answered a missing object by failing; the batch must answer the same
    ``None`` for a ``missing`` frame, consume a non-blob frame's body so the frames after it stay
    aligned, and leave a proof at such a tree unproven in both the prefetched and the lazy reader.
    """

    real = b'{"schema": "ar-invariant/v1"}'
    missing_id, tree_id, blob_id = "a" * 40, "b" * 40, "c" * 40
    stream = io.BytesIO(
        f"{missing_id} missing\n".encode()
        + f"{tree_id} tree 5\n".encode()
        + b"trunk\n"
        + f"{blob_id} blob {len(real)}\n".encode()
        + real
        + b"\n"
    )
    frames = read_blob_frames_if_present(stream, [missing_id, tree_id, blob_id])
    assert frames == {missing_id: None, tree_id: None, blob_id: real}

    memory, reviewed, record, digest = _reviewed_tree(tmp_path)
    absent_blob = "1" * 39 + "0"
    assert (
        subprocess.run(
            ["git", "-C", str(memory), "cat-file", "-e", absent_blob],
            capture_output=True,
            check=False,
        ).returncode
        != 0
    ), "the fixture object id must be absent from the repository"
    listing = f"100644 blob {absent_blob}\t{Path(INVARIANT).name}\n"
    leaves = _mktree(memory, listing)
    directories = _mktree(memory, f"040000 tree {leaves}\t{Path(INVARIANT).parent.name}\n")
    absent_tree = _mktree(memory, f"040000 tree {directories}\t{Path(INVARIANT).parts[0]}\n")
    assert absent_tree != reviewed

    prefetched = ReviewedContent(memory)
    prefetched.prefetch([(absent_tree, record)])
    lazy = ReviewedContent(memory)
    assert prefetched(absent_tree, record, 1, digest) is None
    assert lazy(absent_tree, record, 1, digest) is None


def test_the_hint_names_every_proof_the_deriver_asks_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record stamped by another owner is resolved under that owner's review too.

    The writer's history file is the only file whose rows name the record, so the record's own
    writer owner is the one proof source the row indexes cannot see: the hint must add it, or the
    resolve falls back to a per-proof read.
    """

    owner = "260928-MIK-L24"
    memory = tmp_path / "memory"
    init_repository(memory)
    write_review_tree(memory)
    known = _invariant_record()
    known["writer"] = stamp(owner)
    (memory / INVARIANT).write_text(json.dumps(known, indent=2) + "\n", encoding="utf-8")
    record_written = commit_all(memory, "the record alone, stamped by its own owner")
    reviewed = git(memory, "rev-parse", f"{record_written}^{{tree}}")
    record = RECORD_MODELS["invariant"].model_validate(known)
    path, document = history_document(
        "260928-MIK-L23",
        written_rows=(written(record.id, record.revision, "260928-MIK-L23"),),
        review={**review_fact("260928-MIK-L23"), "tree": reviewed},
    )
    (memory / path).parent.mkdir(parents=True, exist_ok=True)
    (memory / path).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    commit_all(memory, "the writer's closed history")
    (memory / "knowledge" / "invariants" / "INV-SBX002-notes.md").write_text(
        "A companion note, so the owner's tree is a different tree.\n", encoding="utf-8"
    )
    owner_written = commit_all(memory, "the owner's tree, the record unchanged")
    owner_tree = git(memory, "rev-parse", f"{owner_written}^{{tree}}")
    assert owner_tree != reviewed
    path, document = history_document(
        owner,
        review={**review_fact(owner), "tree": owner_tree},
    )
    (memory / path).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    commit_all(memory, "the owner's own closed review")

    snapshot = git_tree_snapshot(memory, "HEAD")
    parsed = parse_tree(snapshot)
    states = RevisionStates.of(parsed.history_files.values(), parsed.converted_reviews)
    requests = states.review_content_requests(indexed.record for indexed in parsed.records.values())
    assert (owner_tree, record.id) in requests, "the record's own writer owner is requested"

    matcher = ReviewedContent(memory)
    matcher.prefetch(requests)
    calls: list[str] = []
    for name in ("run_git", "run_git_bytes", "read_git_blobs_if_present", "_read_blob"):
        original = getattr(reviewed_content_module, name)

        def counting(
            *args: Any, _original: Any = original, _name: str = name, **kwargs: Any
        ) -> Any:
            calls.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(reviewed_content_module, name, counting)
    states.review_content_matches = matcher
    standings = record_standings(parsed, states)
    assert calls == [], "every proof the resolve asked for was read in the prefetch exchange"
    assert _standings(snapshot, matcher) == standings
