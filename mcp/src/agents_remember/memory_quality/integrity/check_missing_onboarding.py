"""Check current worktree additions for missing onboarding pairs."""

from __future__ import annotations

import argparse
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from agents_remember.kernel import filesystem
from agents_remember.kernel.coordination_context.models import CoordinationRequest
from agents_remember.kernel.coordination_context_resolver import (
    CoordinationHints,
    StorageSettings,
    is_sidecar_storage,
    mirror_onboarding_path,
    normalize_rel_path,
    resolve_coordination_context,
    resolve_storage_for_source,
)
from agents_remember.kernel.git_command import run_git
from agents_remember.memory_quality.integrity.onboarding_drift_check.inline import (
    extract_inline_onboarding_block,
)
from agents_remember.worktrees.modules.contract_reader import WorktreeContractReader
from agents_remember.worktrees.modules.git import worktree_candidate_tree

_REGULAR_FILE_MODES = frozenset({"100644", "100755"})


@dataclass(frozen=True)
class MissingOnboarding:
    source_file: str
    storage_mode: str
    expected_onboarding: str
    state: str
    note: str

    def to_dict(self) -> dict[str, str]:
        return {
            "sourceFile": self.source_file,
            "storageMode": self.storage_mode,
            "expectedOnboarding": self.expected_onboarding,
            "state": self.state,
            "note": self.note,
        }


def check_missing_onboarding(
    *,
    code_repository_root: Path,
    onboarding_root: Path,
    settings: StorageSettings,
    code_repository_name: str | None = None,
) -> dict[str, Any]:
    candidates = worktree_added_sources(code_repository_root)
    scoped_repo_path = code_repository_name or code_repository_root.name
    missing = [
        row
        for source_file in candidates
        if (
            row := missing_onboarding_for_source(
                code_repository_root, onboarding_root, settings, scoped_repo_path, source_file
            )
        )
        is not None
    ]
    return {
        "ok": not missing,
        "operation": "check_missing_onboarding",
        "codeRepositoryRoot": code_repository_root.as_posix(),
        "onboardingRoot": onboarding_root.as_posix(),
        "sourceCount": len(candidates),
        "missingCount": len(missing),
        "missing": [row.to_dict() for row in missing],
    }


def worktree_added_sources(repo_root: Path) -> list[str]:
    """Return regular-file additions in the full add-all candidate, not partial index layers."""

    with TemporaryDirectory(prefix="ar-missing-onboarding-") as temporary_directory:
        candidate_tree = worktree_candidate_tree(
            repo_root,
            Path(temporary_directory) / "index",
        )
    result = require_git(
        repo_root,
        [
            "diff-tree",
            "--no-commit-id",
            "--raw",
            "--find-renames",
            "--diff-filter=ACR",
            "-r",
            "-z",
            "HEAD",
            candidate_tree,
        ],
    )
    return sorted(set(parse_raw_diff_tree(result.stdout)))


def missing_onboarding_for_source(
    code_repository_root: Path,
    onboarding_root: Path,
    settings: StorageSettings,
    scoped_repo_path: str,
    source_file: str,
) -> MissingOnboarding | None:
    storage_mode = resolve_storage_for_source(source_file, settings, scoped_repo_path)
    if storage_mode == "disabled":
        return None
    if is_sidecar_storage(storage_mode):
        return _missing_sidecar_onboarding(onboarding_root, source_file, storage_mode)
    if storage_mode == "inline":
        return _missing_inline_onboarding(code_repository_root, source_file, storage_mode)
    return MissingOnboarding(
        source_file=source_file,
        storage_mode=storage_mode,
        expected_onboarding="",
        state="unsupported",
        note=f"Unsupported storage mode '{storage_mode}' for newly added worktree file.",
    )


def _missing_sidecar_onboarding(
    onboarding_root: Path, source_file: str, storage_mode: str
) -> MissingOnboarding | None:
    """The mirrored sidecar this source expects, reported when that file does not exist."""
    expected = mirror_onboarding_path(onboarding_root, source_file)
    if filesystem.exists(expected):
        return None
    return MissingOnboarding(
        source_file=source_file,
        storage_mode=storage_mode,
        expected_onboarding=expected.as_posix(),
        state="missing",
        note="Sidecar onboarding is missing for this newly added worktree file.",
    )


def _missing_inline_onboarding(
    code_repository_root: Path, source_file: str, storage_mode: str
) -> MissingOnboarding | None:
    """The in-source onboarding block, reported when it is absent or unreadable."""
    expected = f"inline:{source_file}"
    try:
        text = filesystem.read_text(code_repository_root / source_file, encoding="utf-8")
    except UnicodeDecodeError:
        return MissingOnboarding(
            source_file=source_file,
            storage_mode=storage_mode,
            expected_onboarding=expected,
            state="unsupported",
            note="Inline onboarding could not be checked because the source is not UTF-8 text.",
        )
    if extract_inline_onboarding_block(text) is not None:
        return None
    return MissingOnboarding(
        source_file=source_file,
        storage_mode=storage_mode,
        expected_onboarding=expected,
        state="missing",
        note="Inline onboarding block is missing for this newly added worktree file.",
    )


def parse_raw_diff_tree(output: str) -> list[str]:
    """Return normalized new-side paths for regular-file additions, copies, and renames."""

    if not output:
        return []
    values = output.split("\0")
    if values.pop() != "":
        raise ValueError("git diff-tree --raw -z output is missing its terminal NUL delimiter")
    paths: list[str] = []
    index = 0
    while index < len(values):
        header = values[index]
        index += 1
        if not header.startswith(":"):
            raise ValueError(f"unexpected git diff-tree --raw header: {header!r}")
        fields = header[1:].split()
        if len(fields) != 5:
            raise ValueError(f"malformed git diff-tree --raw header: {header!r}")
        _old_mode, new_mode, _old_oid, _new_oid, status = fields
        if status.startswith(("R", "C")):
            if index + 1 >= len(values):
                raise ValueError(f"truncated git diff-tree --raw record: {header!r}")
            new_path = values[index + 1]
            index += 2
        else:
            if index >= len(values):
                raise ValueError(f"truncated git diff-tree --raw record: {header!r}")
            new_path = values[index]
            index += 1
        if status.startswith(("A", "R", "C")) and new_mode in _REGULAR_FILE_MODES:
            paths.append(normalize_rel_path(new_path))
    return paths


def require_git(repo_root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    """The one runner, plus this module's contract that any git failure is fatal.

    Returns the completed process rather than its text (the shape the other
    ``require_git`` helpers use) because every caller reads NUL-delimited output,
    which a ``.strip()`` would corrupt. This used to be a sixth copy of ``run_git``
    with the environment guard, the timeout and the explicit encoding missing.
    """

    result = run_git(repo_root, args)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result


def code_repository_name_from_git(repo_root: Path) -> str:
    common_dir = require_git(
        repo_root, ["rev-parse", "--path-format=absolute", "--git-common-dir"]
    ).stdout.strip()
    if common_dir:
        common_path = Path(common_dir)
        if common_path.name == ".git":
            return common_path.parent.name
    return repo_root.name


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--code-repository-root",
        required=True,
        type=Path,
        help="Root directory of the code repository to check.",
    )
    parser.add_argument(
        "--onboarding-root",
        type=Path,
        help=(
            "The onboarding root to check. Two shapes are supported: an official memory repo's "
            "<ar-coordination>/memory-repos/ar-<code-repository-name>/onboarding, or a leaf "
            "enclosure's memory worktree "
            "<ar-coordination>/worktrees/<code-repository-name>/<group>/memory-<worktree-name>/"
            "onboarding -- the root the contract-scoped memory-quality route already measures. "
            "The settings that govern the check come from the coordination root either shape "
            "implies; --settings-path overrides them."
        ),
    )
    parser.add_argument(
        "--topology",
        metavar="external",
        help="Topology for this code repository. `external` is the only supported topology.",
    )
    parser.add_argument(
        "--coordination-root",
        type=Path,
        help="Coordination root. Required for --topology external unless --onboarding-root is supplied.",
    )
    parser.add_argument(
        "--settings-path",
        type=Path,
        help="Override the active settings.md path for this run.",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Stdout format.",
    )
    args = parser.parse_args(argv)

    code_repository_root = args.code_repository_root.resolve()
    code_repository_name = code_repository_name_from_git(code_repository_root)
    requested_root = None if args.onboarding_root is None else args.onboarding_root.resolve()
    context = resolve_coordination_context(
        code_repository_name=code_repository_name,
        workspace_root=code_repository_root.parent,
        code_repository_root=code_repository_root,
        request=CoordinationRequest(
            hints=CoordinationHints(
                topology=args.topology,
                coordination_root=args.coordination_root,
                settings_path=args.settings_path,
                onboarding_root=requested_root,
            ),
            contract_reader=WorktreeContractReader(),
        ),
    )
    # The resolved context supplies the STORAGE settings; the caller's own `--onboarding-root`
    # supplies the tree measured, exactly as the contract-scoped memory-quality route takes its
    # root from the contract and its settings from the scope. The two are the same root for an
    # official memory repo, and they differ for a leaf's memory worktree, whose settings live in
    # the official repo the enclosure was cut from (D-34).
    onboarding_root = context.onboarding_root if requested_root is None else requested_root
    result = check_missing_onboarding(
        code_repository_root=code_repository_root,
        onboarding_root=onboarding_root,
        settings=context.storage,
        code_repository_name=code_repository_name,
    )
    if args.format == "json":
        print(json.dumps(result, indent=2))
    else:
        print_text(result)
    return 0 if result["ok"] else 1


def print_text(result: dict[str, Any]) -> None:
    print(f"sourceCount={result['sourceCount']}")
    print(f"missingCount={result['missingCount']}")
    for row in result["missing"]:
        print(
            "\t".join(
                [
                    row["state"],
                    row["storageMode"],
                    row["sourceFile"],
                    row["expectedOnboarding"],
                    row["note"],
                ]
            )
        )


if __name__ == "__main__":
    raise SystemExit(main())
