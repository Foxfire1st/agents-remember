"""Discover the tests a changed file carries, as stable node ids.

The pipeline names a test only when it can resolve it at the candidate tree, so this reader
handles the two shapes the repository writes: Python ``def test_*`` functions (including class
methods) and JavaScript/TypeScript ``it``/``test`` calls. A file that is not a test file yields
nothing.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

_PY_TEST = re.compile(r"test_.*")
_TS_TEST = re.compile(r"^\s*(?:it|test)(?:\.\w+)?\s*\(\s*(['\"`])(.+?)\1", re.MULTILINE)


@dataclass(frozen=True)
class DiscoveredTest:
    """One resolvable test case and the node id that runs it."""

    path: str
    name: str
    nodeid: str


def is_test_file(rel_path: str) -> bool:
    """Whether a repository-relative path names a test file."""

    normalized = rel_path.replace("\\", "/")
    name = Path(normalized).name
    return (
        "/tests/" in f"/{normalized}"
        or name.startswith("test_")
        or name.endswith("_test.py")
        or ".test." in name
        or ".spec." in name
    )


def scan_python_tests(rel_path: str, source: str) -> list[DiscoveredTest]:
    """Every ``test_*`` function or class method in one Python source."""

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found: list[DiscoveredTest] = []

    def visit(nodes: list[ast.stmt], prefix: str) -> None:
        for child in nodes:
            if isinstance(child, ast.ClassDef):
                visit(child.body, f"{prefix}{child.name}::")
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and _PY_TEST.match(
                child.name
            ):
                nodeid = f"{rel_path}::{prefix}{child.name}"
                found.append(DiscoveredTest(path=rel_path, name=child.name, nodeid=nodeid))

    visit(tree.body, "")
    return found


def scan_ts_js_tests(rel_path: str, source: str) -> list[DiscoveredTest]:
    """Every ``it``/``test`` case title in one JavaScript or TypeScript source."""

    return [
        DiscoveredTest(
            path=rel_path,
            name=match.group(2),
            nodeid=f'{rel_path}::"{match.group(2)}"',
        )
        for match in _TS_TEST.finditer(source)
    ]


def scan_test_files(
    code_root: Path, rel_paths: list[str] | tuple[str, ...]
) -> dict[str, list[DiscoveredTest]]:
    """Read each named test file under the candidate tree and list its cases."""

    found: dict[str, list[DiscoveredTest]] = {}
    for rel_path in rel_paths:
        if not is_test_file(rel_path):
            continue
        path = code_root / rel_path
        if not path.is_file():
            continue
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if rel_path.endswith(".py"):
            cases = scan_python_tests(rel_path, source)
        elif rel_path.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
            cases = scan_ts_js_tests(rel_path, source)
        else:
            cases = []
        if cases:
            found[rel_path] = cases
    return found


__all__ = [
    "DiscoveredTest",
    "is_test_file",
    "scan_python_tests",
    "scan_test_files",
    "scan_ts_js_tests",
]
