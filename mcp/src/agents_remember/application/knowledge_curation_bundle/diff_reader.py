"""Unified-context diff reader for ``ar-curation-bundle/v1``.

Reads unified diff blocks with context from the same :class:`CodeTrees` and pinned
:data:`BLOB_DIFF_ARGS` used by the worklist, recording the canonical unified-context block header
that served each zero-context hunk so downstream Markdown can deduplicate shared context blocks
without weakening subject-based deduplication.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Final

from agents_remember.application.knowledge_worklist.code import BLOB_DIFF_ARGS, CodeTrees, Hunk
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git,
)
from agents_remember.models.knowledge_files.anchor_content import (
    content_identity,
    range_bytes,
)
from agents_remember.models.knowledge_files.unexplained import ABSENT

__all__ = [
    "DEFAULT_CONTEXT_LINES",
    "CurationBundleUnreadable",
    "DiffBlock",
    "DiffReader",
    "ResolvedDiff",
    "normalize_block_header",
]

DEFAULT_CONTEXT_LINES: Final = 3
_HUNK_HEADER: Final = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class CurationBundleUnreadable(ValueError):
    """A comparison input the bundle needs cannot be read: which one, and why."""

    def __init__(self, input_name: str, detail: str) -> None:
        super().__init__(detail)
        self.input = input_name
        self.detail = detail


@dataclass(frozen=True)
class DiffBlock:
    """One context diff block: both sides' spans, canonical header, and exact Git text."""

    old_start: int
    old_count: int
    new_start: int
    new_count: int
    header: str
    text: str

    def covers(self, hunk: Hunk) -> bool:
        return _contains(self.old_start, self.old_count, hunk.old_start, hunk.old_count) and (
            _contains(self.new_start, self.new_count, hunk.new_start, hunk.new_count)
        )


@dataclass(frozen=True)
class ResolvedDiff:
    """One hunk's unified diff text paired with the canonical header of the block that served it."""

    text: str
    block_header: str


def normalize_block_header(line: str) -> str | None:
    """Parse a unified ``@@ -a[,b] +c[,d] @@`` line into its canonical explicit-count header."""

    matched = _HUNK_HEADER.match(line.strip())
    if matched is None:
        return None
    old_start, old_count, new_start, new_count = matched.groups()
    return f"@@ -{int(old_start)},{_count(old_count)} +{int(new_start)},{_count(new_count)} @@"


@dataclass
class DiffReader:
    """Reads one changed hunk's unified diff text with context, from the same code trees."""

    code: CodeTrees
    context_lines: int = DEFAULT_CONTEXT_LINES
    _blocks: dict[tuple[str, str | None, str | None], tuple[DiffBlock, ...]] = field(
        default_factory=dict
    )

    def changed_identity(self, path: str, side: str, hunk: Hunk) -> str:
        """The changed lines' ``sha256`` identity on one side, the worklist's own formula."""

        blob = _blob_at(self.code, path, side)
        start, count = (
            (hunk.old_start, hunk.old_count) if side == "base" else (hunk.new_start, hunk.new_count)
        )
        if blob is None or count == 0:
            return ABSENT
        try:
            data = self.code.objects.blob(blob)
            return content_identity(range_bytes(data, start, start + count - 1))
        except Exception as error:  # a blob the store does not hold: the run cannot be complete
            raise CurationBundleUnreadable(
                "C", f"the changed lines of {path} cannot be read: {error}"
            ) from error

    def resolve(self, path: str, hunk: Hunk) -> ResolvedDiff:
        """The unified diff text and canonical context block header covering ``hunk``."""

        blocks = self._path_blocks(path)
        for block in blocks:
            if block.covers(hunk):
                return ResolvedDiff(text=block.text, block_header=block.header)
        return self._fallback(path, hunk)

    def text(self, path: str, hunk: Hunk) -> str:
        """The exact unified diff of ``hunk``, with this reader's context lines."""

        return self.resolve(path, hunk).text

    def _path_blocks(self, path: str) -> tuple[DiffBlock, ...]:
        base_blob = _blob_at(self.code, path, "base")
        candidate_blob = _blob_at(self.code, path, "candidate")
        key = (path, base_blob, candidate_blob)
        if key not in self._blocks:
            self._blocks[key] = self._read(path, base_blob, candidate_blob)
        return self._blocks[key]

    def _read(
        self, path: str, base_blob: str | None, candidate_blob: str | None
    ) -> tuple[DiffBlock, ...]:
        if base_blob is None or candidate_blob is None:
            return ()
        try:
            # Derive flags from BLOB_DIFF_ARGS so prefix and diff options stay pinned with the
            # worklist while varying only unified context width.
            flags = [flag for flag in BLOB_DIFF_ARGS if not flag.startswith("--unified=")]
            result = run_git(
                self.code.repository,
                [*flags, f"--unified={self.context_lines}", base_blob, candidate_blob],
                GitRunnerOptions(
                    timeout=GIT_METADATA_TIMEOUT_SECONDS,
                    identity={"GIT_DIFF_OPTS": ""},
                    object_inputs=self.code.objects.object_inputs,
                ),
            )
        except Exception as error:
            raise CurationBundleUnreadable(
                "C", f"the diff of {path} cannot be read: {error}"
            ) from error
        if result.returncode != 0:
            raise CurationBundleUnreadable(
                "C",
                f"the diff of {path} cannot be read: {result.stderr.strip() or 'git diff failed'}",
            )
        return _parse_blocks(result.stdout)

    def _fallback(self, path: str, hunk: Hunk) -> ResolvedDiff:
        """The zero-context text of ``hunk`` when no context block covers it."""

        base_blob = _blob_at(self.code, path, "base")
        candidate_blob = _blob_at(self.code, path, "candidate")
        old = _lines(self.code, base_blob)
        new = _lines(self.code, candidate_blob)
        removed = old[hunk.old_start - 1 : hunk.old_start - 1 + hunk.old_count]
        added = new[hunk.new_start - 1 : hunk.new_start - 1 + hunk.new_count]
        header = f"@@ -{hunk.old_start},{hunk.old_count} +{hunk.new_start},{hunk.new_count} @@"
        text = (
            "\n".join([header, *(f"-{line}" for line in removed), *(f"+{line}" for line in added)])
            + "\n"
        )
        return ResolvedDiff(text=text, block_header=header)


def _contains(start: int, count: int, inner_start: int, inner_count: int) -> bool:
    if inner_count == 0:
        # A pure insertion sits between lines, so its position is the boundary before
        # ``inner_start``: an insertion before line 1 (old_start=0) is the block's left edge.
        return start - 1 <= inner_start <= start + count
    return start <= inner_start and inner_start + inner_count - 1 <= start + count - 1


def _parse_blocks(output: str) -> tuple[DiffBlock, ...]:
    blocks: list[DiffBlock] = []
    current: list[str] | None = None
    header: tuple[int, int, int, int] | None = None
    for line in output.splitlines():
        matched = _HUNK_HEADER.match(line)
        if matched is not None:
            if current is not None and header is not None:
                blocks.append(_make_block(header, current))
            old_start, old_count, new_start, new_count = matched.groups()
            header = (
                int(old_start),
                _count(old_count),
                int(new_start),
                _count(new_count),
            )
            current = [line]
            continue
        if current is not None:
            current.append(line)
    if current is not None and header is not None:
        blocks.append(_make_block(header, current))
    return tuple(blocks)


def _make_block(header: tuple[int, int, int, int], lines: list[str]) -> DiffBlock:
    old_start, old_count, new_start, new_count = header
    canonical = f"@@ -{old_start},{old_count} +{new_start},{new_count} @@"
    return DiffBlock(old_start, old_count, new_start, new_count, canonical, "\n".join(lines) + "\n")


def _count(value: str | None) -> int:
    return 1 if value is None else int(value)


def _blob_at(code: CodeTrees, path: str, side: str) -> str | None:
    tree = code.base() if side == "base" else code.candidate()
    return tree.get(path)


def _lines(code: CodeTrees, blob: str | None) -> list[str]:
    if blob is None:
        return []
    try:
        return [
            line.decode("utf-8", "surrogateescape").removesuffix("\n").removesuffix("\r")
            for line in code.objects.blob_lines(blob)
        ]
    except Exception as error:
        raise CurationBundleUnreadable(
            "C", f"the code blob {blob} cannot be read: {error}"
        ) from error
