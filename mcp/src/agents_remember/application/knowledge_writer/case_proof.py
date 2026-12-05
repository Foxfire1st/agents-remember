"""A proof that names a test case by its lines, resolved at the code candidate (MIK-R194 rules 1-3).

The writer's own resolution of a range proof lives here rather than in :mod:`authoring`, which keeps
only the call: the check parses the candidate bytes, asks whether any ``path::name`` really reaches the
case through the code snapshot's own resolver, and answers the titles the proof's evidence pairs with.
That pairing is deliberately separate from name eligibility: a literal case inside a computed
``describe`` suite is reached by no name and still pairs its evidence by its own title, while a case
whose OWN title is computed pairs with nothing.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from agents_remember.application.knowledge_writer.code_anchors import AnchorResolutionError
from agents_remember.application.knowledge_writer.handoff import (
    EntryRequest,
    TestFileMention,
    TestRangeReference,
    TestReference,
)
from agents_remember.application.knowledge_writer.report import CitedTest
from agents_remember.errors import GrammarUnavailableError
from agents_remember.memory_quality.style.citations import grammars

CLASS_TEST_DETAIL = "names a class, not a test method"

__all__ = ["CLASS_TEST_DETAIL", "CaseProof", "cited_test", "proven_tests", "range_proof"]


@dataclass(frozen=True)
class CaseProof:
    """What a range proof came to: its locator and pairing titles, or the reason it writes nothing."""

    locator: Mapping[str, Any] | None = None
    titles: tuple[str, ...] = ()
    refusal: str | None = None


def range_proof(code: Any, test: TestRangeReference) -> CaseProof:
    """The locator and pairing titles of one range proof at C, or why the lines are no case."""

    document = test.locator.document
    start, end = int(document["start"]), int(document["end"])
    try:
        lines = code.blob_bytes(test.path).decode("utf-8").split("\n")
    except (AnchorResolutionError, UnicodeDecodeError) as error:
        return CaseProof(refusal=str(error))
    try:
        with grammars.repository_language_set_scope(getattr(code, "root", None)):
            found = grammars.test_case_range(
                test.path, lines, start, end, _reaches(code, test, start, end)
            )
    except GrammarUnavailableError as error:
        return CaseProof(refusal=str(error))
    if isinstance(found, str):
        return CaseProof(refusal=found)
    return CaseProof(locator=dict(document), titles=found.titles)


def _reaches(
    code: Any, test: TestRangeReference, start: int, end: int
) -> Callable[[str], str | None]:
    """``path::title`` asked of the snapshot's resolver: a reason, or ``None`` when it reaches THIS case.

    Resolving is not the question. A name can resolve to an ordinary declaration in the same file, or to
    another case, and either way the range is still the only proof of this one; the name reaches the case
    only when its own anchor holds the very bytes this case's extent holds.
    """

    try:
        extent = code.resolve(test.path, {"kind": "line_range", "start": start, "end": end})
    except AnchorResolutionError:
        extent = None

    def ask(title: str) -> str | None:
        try:
            named = code.resolve(test.path, {"kind": "symbol", "name": title})
        except AnchorResolutionError as error:
            return str(error)
        if extent is not None and named.content != extent.content:
            return f"'{title}' resolves to another construct in {test.path}"
        return None

    return ask


def proven_tests(
    proofs: Iterable[Any], write: Callable[[Any], tuple[str, tuple[Any, ...]]]
) -> dict[Any, str]:
    """Each cited test's outcome, from the proofs written and the tests each proof pairs with.

    A ``path::name`` proof is cited by its own name, so it lands under its own reference. A range proof
    is cited by nothing, so it lands only under the titles its case pairs with, and the first outcome
    recorded for a title stands: a case proved twice is one result, not the last writer's.
    """

    proven: dict[Any, str] = {}
    for proof in proofs:
        outcome, paired = write(proof)
        if not isinstance(proof.test, TestRangeReference):
            proven[proof.test] = outcome
        for test in paired:
            proven.setdefault(test, outcome)
    return proven


def _python_class_names(code: Any, path: str) -> frozenset[str]:
    """Qualified names of ``class`` definitions in a Python source blob at C."""

    if not path.endswith(".py"):
        return frozenset()
    try:
        tree = ast.parse(code.blob_bytes(path))
    except (AnchorResolutionError, SyntaxError, UnicodeDecodeError, ValueError):
        return frozenset()
    names: set[str] = set()

    def walk(node: ast.AST, prefix: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                qual = (*prefix, child.name)
                names.add(".".join(qual))
                walk(child, qual)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, (*prefix, child.name))
            else:
                walk(child, prefix)

    walk(tree, ())
    return frozenset(names)


def cited_test(
    code: Any,
    entry: EntryRequest,
    test: TestReference | TestFileMention,
    proven: Mapping[Any, str],
) -> CitedTest | None:
    """What became of one test the evidence names: proved, awaiting a facet, or unresolvable."""

    if isinstance(test, TestFileMention):
        # A bare test-file prose mention is covered once this entry wrote a proof in that file.
        if any(
            getattr(proven_ref, "path", None) == test.path and outcome.startswith("proof ")
            for proven_ref, outcome in proven.items()
        ):
            return None
        return CitedTest(
            test.spelling,
            "unresolvable",
            "the evidence names this test file but no test in it; write "
            f"'{test.path}::<name>' (or '{test.path} -k <name>') to prepare a proof",
        )
    if test in proven:
        return CitedTest(test.spelling, "proof_written", proven[test])
    try:
        code.resolve(test.path, {"kind": "symbol", "name": test.name})
    except AnchorResolutionError as error:
        return CitedTest(test.spelling, "unresolvable", str(error))
    if test.name in _python_class_names(code, test.path):
        return CitedTest(
            test.spelling,
            "needs_facet",
            f"'{test.spelling}' {CLASS_TEST_DETAIL}; add a 'proofs' item naming "
            f"'{test.spelling}::<method>' for each proving test method "
            f"(draft from the statement: {entry.statement[:200]!r})",
        )
    return CitedTest(
        test.spelling,
        "needs_facet",
        "the test resolves at C; the curator authors its facet in 'proofs' to record it "
        f"(draft from the statement: {entry.statement[:200]!r})",
    )
