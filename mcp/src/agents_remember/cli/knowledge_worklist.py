"""CLI adapter: compute the change-to-knowledge worklist (MIK-R08) for a leaf or for named sides.

    agents-remember knowledge-worklist --contract CONTRACT [--no-persist] [--json]
    agents-remember knowledge-worklist --code REPO --base B (--candidate C | --code-worktree DIR)
                                       --memory REPO --memory-base K_B
                                       (--memory-candidate REV | --memory-worktree DIR)
                                       [--maintenance-scope] [--owner LEAF] [--output FILE]
                                       [--cache-dir DIR] [--coordination-root DIR] [--json]
    agents-remember knowledge-worklist ... --bundle-dir DIR [--json]

``--contract`` computes a leaf's worklist using the code and memory base commits recorded in its
series contract, as the curator's memory-quality run does. It persists the worklist beside the
contract unless ``--no-persist`` is given. The explicit form accepts all four sides for evidence
runs on scratch copies and writes only the named ``--output`` file. The command prints the
worklist as JSON.

``--bundle-dir`` publishes the shared ``ar-curation-bundle/v1`` pair instead: ``curation-bundle.json``
and ``curation-bundle.md`` under the named directory. It implies no persisted worklist and no
converted-base cache, captures ``--code-worktree`` through the scratch-store capture, and prints
the bundle digest and both paths.

Exit status: 0 for a complete worklist or bundle, 1 for an incomplete one, 2 when no worklist
applies (both memory sides are unconverted, the contract is not a leaf's, or a refused request).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from agents_remember.application.knowledge_curation_bundle import (
    BundleRefusal,
    BundleRequest,
    build_for_request,
    write_bundle_pair,
)
from agents_remember.application.knowledge_worklist import (
    ExplicitSides,
    leaf_worklist,
    persist_worklist,
    worklist_for_sides,
)
from agents_remember.worktrees.worktree_contract import load_contract


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--contract", type=Path, help="A leaf's series contract.")
    parser.add_argument("--code", type=Path, help="The code repository.")
    parser.add_argument("--base", help="B: the code base commit.")
    parser.add_argument("--candidate", help="C: a code commit or tree.")
    parser.add_argument("--code-worktree", type=Path, help="C: a code working tree to capture.")
    parser.add_argument("--memory", type=Path, help="The memory repository.")
    parser.add_argument("--memory-base", help="K_B: the memory base commit.")
    parser.add_argument("--memory-candidate", help="K_C: a memory commit or tree.")
    parser.add_argument("--memory-worktree", type=Path, help="K_C: a memory working tree.")
    parser.add_argument(
        "--maintenance-scope",
        action="store_true",
        help="Classify every K_B entry (knowledgeMaintenanceScope: true).",
    )
    parser.add_argument("--owner", help="The leaf the worklist is for.")
    parser.add_argument("--output", type=Path, help="Also write the worklist to this file.")
    parser.add_argument(
        "--cache-dir",
        type=Path,
        help="Cache converted bases here (never inside a Git working tree).",
    )
    parser.add_argument(
        "--coordination-root",
        type=Path,
        help="Where requirement endpoints' owning tasks live (MIK-R14); omit to resolve none.",
    )
    parser.add_argument(
        "--bundle-dir",
        type=Path,
        help="Publish the ar-curation-bundle/v1 JSON/Markdown pair under this directory.",
    )
    parser.add_argument(
        "--no-persist",
        action="store_true",
        help="With --contract, compute the worklist without writing knowledge-worklist.json.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print JSON output (default; accepted for parity with other knowledge commands).",
    )


def _explicit(args: argparse.Namespace) -> ExplicitSides | str:
    missing = [
        flag
        for flag, value in (
            ("--code", args.code),
            ("--base", args.base),
            ("--memory", args.memory),
            ("--memory-base", args.memory_base),
        )
        if value is None
    ]
    if missing:
        return f"missing {', '.join(missing)}"
    if (args.candidate is None) == (args.code_worktree is None):
        return "name exactly one of --candidate and --code-worktree"
    if (args.memory_candidate is None) == (args.memory_worktree is None):
        return "name exactly one of --memory-candidate and --memory-worktree"
    return ExplicitSides(
        code_repository=args.code.resolve(),
        base=args.base,
        memory_repository=args.memory.resolve(),
        memory_base=args.memory_base,
        memory_candidate=(
            args.memory_worktree.resolve()
            if args.memory_worktree is not None
            else args.memory_candidate
        ),
        code_candidate=args.candidate,
        code_worktree=None if args.code_worktree is None else args.code_worktree.resolve(),
        maintenance_scope=args.maintenance_scope,
        owner=args.owner,
        cache_directory=args.cache_dir,
        coordination_root=args.coordination_root,
    )


def run(args: argparse.Namespace) -> int:
    if args.bundle_dir is not None:
        return _bundle(args)
    if args.contract is not None:
        document = leaf_worklist(load_contract(args.contract), persist=not args.no_persist)
    else:
        sides = _explicit(args)
        if isinstance(sides, str):
            print(json.dumps({"error": sides}))
            return 2
        document = worklist_for_sides(sides)
    if document is None:
        print(json.dumps({"state": "not-applicable", "detail": "no memory side is converted"}))
        return 2
    if args.output is not None:
        persist_worklist(args.output, document)
    print(json.dumps(document, indent=2, sort_keys=True))
    return 0 if document["state"] == "complete" else 1


def _bundle(args: argparse.Namespace) -> int:
    """Publish the shared bundle pair under ``--bundle-dir``; print its digest and both paths."""

    request = _bundle_request(args)
    if isinstance(request, str):
        print(json.dumps({"error": request}))
        return 2
    try:
        built, _ = build_for_request(request)
    except BundleRefusal as refusal:
        print(json.dumps({"error": refusal.code, "detail": refusal.detail}))
        return 2
    report, markdown_report = write_bundle_pair(args.bundle_dir.resolve(), built)
    document = built.document
    print(
        json.dumps(
            {
                "state": document.get("state"),
                "bundleDigest": document.get("bundleDigest"),
                "summary": document.get("summary"),
                "report": report.as_posix(),
                "markdownReport": markdown_report.as_posix(),
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0 if document.get("state") == "complete" else 1


def _bundle_request(args: argparse.Namespace) -> BundleRequest | str:
    if args.contract is not None:
        return BundleRequest(
            contract_path=args.contract,
            coordination_root=args.coordination_root,
        )
    sides = _explicit(args)
    if isinstance(sides, str):
        return sides
    return BundleRequest(
        code_repository=sides.code_repository,
        base=sides.base,
        candidate=sides.code_candidate,
        code_worktree=sides.code_worktree,
        memory_repository=sides.memory_repository,
        memory_base=sides.memory_base,
        memory_candidate=sides.memory_candidate,
        owner=sides.owner,
        maintenance_scope=sides.maintenance_scope,
        coordination_root=sides.coordination_root,
    )
