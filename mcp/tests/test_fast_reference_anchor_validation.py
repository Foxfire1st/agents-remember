"""Deterministic proofs for fast reference-anchor validation and resolution.

Verifies:
- ``anchor_content.blob_lines`` byte-for-byte parity with the reference splitlines+rejoin definition.
- ``language_cache.select_platform_wheel`` memoizes ``sys_tags()`` once per process, reacts to
  distinct wheel tuples and ``AR_LANGUAGE_CACHE`` env overrides, and ignores invalid wheel names.
- ``reference_anchors.observations_of`` enters ``repository_language_set_scope`` and
  ``extents.definition_scope`` once and bounds per-file ``git_blob_id``, ``blob_lines``, and
  ``extents.definitions`` calls to at most once per unique readable file across scaling anchor counts.
- Same-blob anchors with wrong recorded ``content`` remain refused (``stale:content``).
- Repeated ``observations_of``, ``check_references``, and ``fix_references`` calls remain
  independent across file mutations with zero cross-call state retention.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from agents_remember.errors import SourceFileUnavailableError
from agents_remember.memory_quality import reference_anchors, reference_state
from agents_remember.memory_quality.knowledge_validator import CodePathSet, KnowledgeTree
from agents_remember.memory_quality.reference_anchors import (
    CURRENT,
    MOVED_RANGE,
    STALE_BLOB,
    STALE_CONTENT,
    STALE_PATH_ABSENT,
    STALE_UNRESOLVED,
    observations,
)
from agents_remember.memory_quality.reference_state import (
    check_references,
    fix_references,
    git_blob_id,
    located,
    refreshed_anchor,
)
from agents_remember.memory_quality.style.citations import extents, grammars, language_cache
from agents_remember.memory_quality.style.citations.language_catalog import WheelArtifact
from agents_remember.models.knowledge_files import anchor_content
from agents_remember.models.knowledge_files.anchor_content import blob_lines, content_identity
from knowledge_validator_test_support import encode, tree
from packaging.tags import sys_tags

SOURCE = "pkg/module.py"
PLAIN = "notes/readme.txt"
SOURCE_BYTES = (
    b"def alpha():\n    return 1\n\ndef beta():\n    return 2\n\ndef gamma():\n    return 3\n"
)


def _reference_blob_lines(data: bytes) -> list[bytes]:
    lines = data.splitlines(keepends=True)
    joined: list[bytes] = []
    for piece in lines:
        if joined and not joined[-1].endswith(b"\n"):
            joined[-1] += piece
        else:
            joined.append(piece)
    return joined


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\n",
        b"\n\n",
        b"a",
        b"a\n",
        b"a\nb",
        b"a\nb\n",
        b"a\r\nb\r\n",
        b"a\rb\n",
        b"a\vb\fc",
        b"\r",
        b"\r\r\n\x0b\x0c\x85",
        b"\xff\xfe\n\x80",
        b"\xff\xfe\r\x80\n\x81\r\n\x82",
    ],
)
def test_blob_lines_matches_reference_rejoin_across_edge_cases(payload: bytes) -> None:
    assert blob_lines(payload) == _reference_blob_lines(payload)


def test_select_platform_wheel_memoizes_sys_tags_and_reacts_to_inputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    language_cache._supported_platform_tags.cache_clear()
    language_cache._select_platform_wheel_cached.cache_clear()

    sys_tags_calls = 0
    real_sys_tags = sys_tags

    def counted_sys_tags() -> Iterator[Any]:
        nonlocal sys_tags_calls
        sys_tags_calls += 1
        return real_sys_tags()

    monkeypatch.setattr(language_cache, "sys_tags", counted_sys_tags)

    top_tags = list(real_sys_tags())[:2]
    first_tag, second_tag = top_tags[0], top_tags[1]
    wheel_high = WheelArtifact(
        filename=f"demo-1.0.0-{first_tag.interpreter}-{first_tag.abi}-{first_tag.platform}.whl",
        url="https://example.invalid/high.whl",
        sha256="a" * 64,
    )
    wheel_low = WheelArtifact(
        filename=f"demo-1.0.0-{second_tag.interpreter}-{second_tag.abi}-{second_tag.platform}.whl",
        url="https://example.invalid/low.whl",
        sha256="b" * 64,
    )
    wheel_bad = WheelArtifact(
        filename="not-a-valid-wheel-name.whl",
        url="https://example.invalid/bad.whl",
        sha256="c" * 64,
    )

    # Repeated calls with the same list or distinct wheel tuples invoke sys_tags at most once.
    for _ in range(5):
        assert (
            language_cache.select_platform_wheel([wheel_bad, wheel_low, wheel_high]) == wheel_high
        )
    assert language_cache.select_platform_wheel([wheel_bad, wheel_low]) == wheel_low
    assert language_cache.select_platform_wheel([wheel_bad]) is None
    assert sys_tags_calls == 1

    # AR_LANGUAGE_CACHE resolution stays dynamic across env changes.
    first_cache = tmp_path / "cache-one"
    second_cache = tmp_path / "cache-two"
    monkeypatch.setenv(language_cache.CACHE_ENV_VAR, str(first_cache))
    assert language_cache.resolve_language_cache_root() == first_cache.resolve()
    monkeypatch.setenv(language_cache.CACHE_ENV_VAR, str(second_cache))
    assert language_cache.resolve_language_cache_root() == second_cache.resolve()


def _anchor(
    locator: dict[str, Any],
    *,
    data: bytes = SOURCE_BYTES,
    path: str = SOURCE,
    blob: str | None = None,
    content: str | None = None,
) -> dict[str, Any]:
    found = located(path, data, locator)
    assert found is not None or content is not None
    return {
        "locator": locator,
        "blob": git_blob_id(data) if blob is None else blob,
        "content": content_identity(found) if content is None and found is not None else content,
    }


def _multi_anchor_tree(anchors: list[dict[str, Any]], *, own: str = SOURCE) -> KnowledgeTree:
    document = {
        "schema": "ar-onboarding-file/v1",
        "path": own,
        "references": {
            str(index): {"targets": [{"kind": "code", "anchor": anchor}]}
            for index, anchor in enumerate(anchors, start=1)
        },
        "realizes": [],
    }
    return tree(
        {
            f"onboarding/{own}.json": encode(document),
            f"onboarding/{own}.md": b"# module.py\n\nSee references.\n",
        }
    )


@pytest.mark.parametrize("repeat_factor", [1, 3])
def test_observations_of_bounds_per_file_work_and_scope_entries_across_anchor_counts(
    monkeypatch: pytest.MonkeyPatch, repeat_factor: int
) -> None:
    anchors: list[dict[str, Any]] = []
    for _ in range(repeat_factor):
        anchors.extend(
            [
                _anchor({"kind": "file"}),
                _anchor({"kind": "line_range", "start": 1, "end": 2}),
                _anchor({"kind": "symbol", "name": "alpha"}),
                _anchor({"kind": "symbol", "name": "beta"}, blob="0" * 40),
                _anchor(
                    {"kind": "line_range", "start": 1, "end": 1},
                    blob="0" * 40,
                    content=content_identity(b"def gamma():\n"),
                ),
                # Same-blob anchor with wrong recorded content must still refuse (stale:content).
                _anchor({"kind": "symbol", "name": "gamma"}, content="sha256:" + "0" * 64),
            ]
        )

    memtree = _multi_anchor_tree(anchors)
    code = CodePathSet(label="pinned", paths=frozenset({SOURCE}), contents={SOURCE: SOURCE_BYTES})

    counts = {"blob": 0, "lines": 0, "defs": 0, "scope": 0}
    real_blob = reference_anchors.git_blob_id
    real_state_blob = reference_state.git_blob_id
    real_lines = reference_anchors.blob_lines
    real_state_lines = reference_state.blob_lines
    real_ac_lines = anchor_content.blob_lines
    real_defs = extents.definitions
    real_scope = grammars.repository_language_set_scope

    def spy_blob(data: bytes) -> str:
        counts["blob"] += 1
        return real_blob(data)

    def spy_state_blob(data: bytes) -> str:
        counts["blob"] += 1
        return real_state_blob(data)

    def spy_lines(data: bytes) -> list[bytes]:
        counts["lines"] += 1
        return real_lines(data)

    def spy_state_lines(data: bytes) -> list[bytes]:
        counts["lines"] += 1
        return real_state_lines(data)

    def spy_ac_lines(data: bytes) -> list[bytes]:
        counts["lines"] += 1
        return real_ac_lines(data)

    def spy_defs(path: str, lines: Any) -> dict[str, list[extents.Extent]]:
        counts["defs"] += 1
        return real_defs(path, lines)

    @contextmanager
    def spy_scope(repo_root: Path | None) -> Iterator[Any]:
        counts["scope"] += 1
        with real_scope(repo_root) as bound:
            yield bound

    monkeypatch.setattr(reference_anchors, "git_blob_id", spy_blob)
    monkeypatch.setattr(reference_state, "git_blob_id", spy_state_blob)
    monkeypatch.setattr(reference_anchors, "blob_lines", spy_lines)
    monkeypatch.setattr(reference_state, "blob_lines", spy_state_lines)
    monkeypatch.setattr(anchor_content, "blob_lines", spy_ac_lines)
    monkeypatch.setattr(extents, "definitions", spy_defs)
    monkeypatch.setattr(grammars, "repository_language_set_scope", spy_scope)

    observed = observations(memtree, code)
    assert len(observed) == 6 * repeat_factor
    by_number = {int(item.field.split(".")[1]): item.state for item in observed}
    expected_cycle = [CURRENT, CURRENT, CURRENT, STALE_BLOB, MOVED_RANGE, STALE_CONTENT]
    assert [by_number[i] for i in range(1, 6 * repeat_factor + 1)] == expected_cycle * repeat_factor
    assert counts == {"blob": 1, "lines": 1, "defs": 1, "scope": 1}
    assert extents._definitions_in_call.get() is None


def test_observations_of_preserves_unavailable_absent_and_unsupported_grammar_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_calls: list[str] = []

    class FaultyCodeTree:
        label = "faulty"

        def read(self, path: str) -> bytes | None:
            read_calls.append(path)
            if path == "broken.py":
                raise SourceFileUnavailableError("blob unreadable")
            if path == "absent.py":
                return None
            if path == PLAIN:
                return b"plain text line\n"
            return None

    anchors = [
        {
            "path": "broken.py",
            "locator": {"kind": "file"},
            "blob": "0" * 40,
            "content": "sha256:" + "1" * 64,
        },
        {
            "path": "broken.py",
            "locator": {"kind": "line_range", "start": 1, "end": 1},
            "blob": "0" * 40,
            "content": "sha256:" + "1" * 64,
        },
        {
            "path": "absent.py",
            "locator": {"kind": "file"},
            "blob": "0" * 40,
            "content": "sha256:" + "1" * 64,
        },
        {
            "path": "absent.py",
            "locator": {"kind": "symbol", "name": "missing"},
            "blob": "0" * 40,
            "content": "sha256:" + "1" * 64,
        },
        {
            "locator": {"kind": "symbol", "name": "anything"},
            "blob": git_blob_id(b"plain text line\n"),
            "content": "sha256:" + "1" * 64,
        },
    ]
    memtree = _multi_anchor_tree(anchors, own=PLAIN)

    defs_called = 0
    real_defs = extents.definitions

    def spy_defs(path: str, lines: Any) -> dict[str, list[extents.Extent]]:
        nonlocal defs_called
        defs_called += 1
        return real_defs(path, lines)

    monkeypatch.setattr(extents, "definitions", spy_defs)

    observed = observations(memtree, FaultyCodeTree())  # type: ignore[arg-type]
    assert [item.state for item in observed] == [
        "not-indexed",
        "not-indexed",
        STALE_PATH_ABSENT,
        STALE_PATH_ABSENT,
        STALE_UNRESOLVED,
    ]
    assert observed[0].reason == observed[1].reason == "blob unreadable"
    assert read_calls == ["broken.py", "absent.py", PLAIN]
    assert defs_called == 0


def test_repeated_calls_stay_independent_across_mutations_and_reuse_within_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code_root = tmp_path / "code"
    memory_root = tmp_path / "memory"
    src_file = code_root / SOURCE
    src_file.parent.mkdir(parents=True)
    src_file.write_bytes(SOURCE_BYTES)

    (memory_root / "knowledge").mkdir(parents=True)
    (memory_root / "knowledge" / "layout.json").write_text('{"schema":"ar-layout/v1"}\n')
    sidecar_path = memory_root / f"onboarding/{SOURCE}.json"
    sidecar_path.parent.mkdir(parents=True)
    document = {
        "schema": "ar-onboarding-file/v1",
        "path": SOURCE,
        "references": {
            "1": {
                "targets": [
                    {"kind": "code", "anchor": _anchor({"kind": "symbol", "name": "alpha"})}
                ]
            },
            "2": {
                "targets": [{"kind": "code", "anchor": _anchor({"kind": "symbol", "name": "beta"})}]
            },
            "3": {
                "targets": [
                    {
                        "kind": "code",
                        "anchor": _anchor({"kind": "line_range", "start": 1, "end": 2}),
                    }
                ]
            },
        },
        "realizes": [],
    }
    sidecar_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")

    # Mutate file so blob changes while alpha/beta bodies shift down by 1 line.
    shifted = b"# header\n" + SOURCE_BYTES
    src_file.write_bytes(shifted)

    defs_calls = 0
    real_defs = extents.definitions

    def spy_defs(path: str, lines: Any) -> dict[str, list[extents.Extent]]:
        nonlocal defs_calls
        defs_calls += 1
        return real_defs(path, lines)

    monkeypatch.setattr(extents, "definitions", spy_defs)

    # First check_references parses the shifted file at most once across both symbol anchors.
    first_check = check_references(memory_root, code_root)
    assert first_check["states"] == {"current": 2, "stale": 1}
    assert defs_calls == 1
    assert extents._definitions_in_call.get() is None

    # Second call after mutating beta reflects the mutation immediately (zero cross-call cache).
    mutated = shifted.replace(b"return 2", b"return 99")
    src_file.write_bytes(mutated)
    second_check = check_references(memory_root, code_root)
    assert second_check["states"] == {"current": 1, "stale": 2}
    assert defs_calls == 2
    assert extents._definitions_in_call.get() is None

    # fix_references reuses per-call definitions and updates moved anchors (alpha + line_range).
    fixed = fix_references(memory_root, code_root)
    assert fixed["refreshedAnchors"] == 2
    assert fixed["rewrittenSidecars"] == [f"onboarding/{SOURCE}.json"]
    assert extents._definitions_in_call.get() is None

    # located / refreshed_anchor default kwargs remain backward compatible with explicit lines/bound.
    lines = tuple(blob_lines(mutated))
    bound = extents.definitions(SOURCE, extents.source_lines(mutated))
    loc = {"kind": "symbol", "name": "alpha"}
    assert located(SOURCE, mutated, loc) == located(SOURCE, mutated, loc, lines=lines, bound=bound)
    stale_anchor = _anchor({"kind": "line_range", "start": 1, "end": 2})
    assert refreshed_anchor(SOURCE, stale_anchor, mutated) == refreshed_anchor(
        SOURCE, stale_anchor, mutated, lines=lines, bound=bound
    )


@pytest.mark.parametrize("dry_run", [True, False])
def test_fix_references_single_pass_parity_and_o1_only_lookup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, dry_run: bool
) -> None:
    code_root = tmp_path / "code"
    memory_root = tmp_path / "memory"
    src_file = code_root / SOURCE
    src_file.parent.mkdir(parents=True)
    src_file.write_bytes(b"# shifted header\n" + SOURCE_BYTES.replace(b"return 2", b"return 99"))

    (memory_root / "knowledge").mkdir(parents=True)
    (memory_root / "knowledge" / "layout.json").write_text('{"schema":"ar-memory-layout/v2"}\n')
    sidecar_rel = f"onboarding/{SOURCE}.json"
    excl_rel = "onboarding/pkg/excluded.py.json"
    malformed_excl = "onboarding/pkg/malformed_excl.py.json"
    for p in (memory_root / sidecar_rel, memory_root / excl_rel, memory_root / malformed_excl):
        p.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema": "ar-onboarding-file/v1",
        "path": SOURCE,
        "references": {
            "1": {
                "targets": [
                    {"kind": "code", "anchor": _anchor({"kind": "symbol", "name": "alpha"})}
                ]
            },
            "2": {
                "targets": [{"kind": "code", "anchor": _anchor({"kind": "symbol", "name": "beta"})}]
            },
            "3": {
                "targets": [
                    {
                        "kind": "code",
                        "anchor": _anchor({"kind": "line_range", "start": 1, "end": 2}),
                    }
                ]
            },
        },
        "realizes": [],
    }
    (memory_root / sidecar_rel).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    (memory_root / excl_rel).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    (memory_root / malformed_excl).write_text(
        json.dumps({"schema": "ar-onboarding-file/v1", "path": "pkg/m.py", "references": "bad"}),
        encoding="utf-8",
    )

    def _forbid_check_refs(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("fix_references must compute stale in a single pass")

    defs_calls = 0
    real_defs = extents.definitions

    def _spy_defs(path: str, lines: Any) -> dict[str, list[extents.Extent]]:
        nonlocal defs_calls
        defs_calls += 1
        return real_defs(path, lines)

    monkeypatch.setattr(reference_state, "check_references", _forbid_check_refs)
    monkeypatch.setattr(extents, "definitions", _spy_defs)

    fixed = fix_references(
        memory_root, code_root, dry_run=dry_run, exclude=(excl_rel, malformed_excl)
    )
    assert defs_calls == 1
    assert reference_state._working_files_in_call.get() is None
    assert extents._definitions_in_call.get() is None
    assert fixed["unreadableSidecars"] == []

    # Compare stale list against a real check_references pass on the post-call disk state
    monkeypatch.undo()
    expected_stale = check_references(memory_root, code_root)["reportOnlyFindings"]
    assert fixed["stale"] == expected_stale

    # O(1) `only` path avoids onboarding.rglob
    def _forbid_rglob(self: Path, pattern: str) -> Any:
        raise AssertionError(f"rglob({pattern!r}) forbidden when only= is supplied")

    monkeypatch.setattr(Path, "rglob", _forbid_rglob)
    single = fix_references(memory_root, code_root, dry_run=True, only=sidecar_rel)
    assert single["ok"] is True
    assert (
        single["stale"]
        == check_references(memory_root, code_root, only=sidecar_rel)["reportOnlyFindings"]
    )
