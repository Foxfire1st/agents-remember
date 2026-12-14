"""Memory repository initialization helpers."""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path
from typing import Any

from agents_remember.kernel.git_command import run_git
from agents_remember.kernel.memory_ignore import BRIEFS_IGNORE_TEXT, ignore_briefs
from agents_remember.kernel.primitives.runtime_config import (
    McpRuntimeConfig,
)

DEFAULT_BRANCH_CONFIG_KEY = "agents-remember.defaultBranch"

# The layout marker (MIK-R21 rule 1, MIK-R24 rule 9): a new memory repository is created in the
# text format. The bytes are the canonical formatting of
# ``{"schema": "ar-memory-layout/v2", "conversion": "1"}`` (``models.knowledge_files``), spelled
# here because the kernel ranks below the models; a test pins them to the formatter's output.
LAYOUT_MARKER_RELATIVE = ("knowledge", "layout.json")
LAYOUT_MARKER_TEXT = '{\n  "conversion": "1",\n  "schema": "ar-memory-layout/v2"\n}\n'
LEGACY_DATABASE_NAME = "knowledge.sqlite"
MEMORY_PRE_PUSH_HOOK_MARKER = "# agents-remember-managed: memory-pre-push-v1"


def _memory_pre_push_hook_script(provisioned_python: str) -> str:
    quoted_py = shlex.quote(provisioned_python)
    return (
        "#!/usr/bin/env sh\n"
        f"{MEMORY_PRE_PUSH_HOOK_MARKER}\n"
        "# Mechanical pre-push verification for AR series master memory branches (L92-R3).\n"
        "\n"
        'repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)" || exit 1\n'
        'push_updates="$(cat)" || {\n'
        '  echo "[pre-push] could not read Git\'s ref-update stream" >&2\n'
        "  exit 1\n"
        "}\n"
        "\n"
        "_resolve_verify_python() {\n"
        '  if [ -n "${AR_VERIFY_PYTHON:-}" ]; then\n'
        "    printf '%s\\n' \"$AR_VERIFY_PYTHON\"\n"
        "    return 0\n"
        "  fi\n"
        f"  provisioned={quoted_py}\n"
        '  if [ -x "$provisioned" ]; then\n'
        "    printf '%s\\n' \"$provisioned\"\n"
        "    return 0\n"
        "  fi\n"
        '  ar_cli="$(command -v agents-remember 2>/dev/null || true)"\n'
        '  if [ -n "$ar_cli" ] && [ -r "$ar_cli" ]; then\n'
        '    shebang="$(head -n 1 "$ar_cli" 2>/dev/null || true)"\n'
        '    case "$shebang" in\n'
        "      '#!'*)\n"
        '        cand="${shebang#\\#!}"\n'
        "        cand=\"$(printf '%s' \"$cand\" | awk '{print $1}')\"\n"
        '        if [ -x "$cand" ]; then\n'
        "          printf '%s\\n' \"$cand\"\n"
        "          return 0\n"
        "        fi\n"
        "        ;;\n"
        "    esac\n"
        "  fi\n"
        "  command -v python3 2>/dev/null || true\n"
        "}\n"
        "\n"
        "checked_verifier=0\n"
        'verify_py=""\n'
        "printf '%s\\n' \"$push_updates\" | while IFS=' ' read -r local_ref local_oid remote_ref remote_oid; do\n"
        '  [ -n "${local_ref:-}" ] || continue\n'
        '  [ "$local_ref" = "(delete)" ] && continue\n'
        '  case "${local_oid:-}" in\n'
        "    ''|0000000000000000000000000000000000000000|0000000000000000000000000000000000000000000000000000000000000000)\n"
        "      continue\n"
        "      ;;\n"
        "  esac\n"
        '  target_branch=""\n'
        '  case "${remote_ref:-}" in\n'
        '    refs/heads/ar/*) target_branch="${remote_ref#refs/heads/}" ;;\n'
        "  esac\n"
        '  if [ -z "$target_branch" ]; then\n'
        '    case "$local_ref" in\n'
        '      refs/heads/ar/*) target_branch="${local_ref#refs/heads/}" ;;\n'
        "    esac\n"
        "  fi\n"
        '  [ -n "$target_branch" ] || continue\n'
        "\n"
        '  if [ "$checked_verifier" -eq 0 ]; then\n'
        '    verify_py="$(_resolve_verify_python)"\n'
        '    if [ -z "$verify_py" ] || ! [ -x "$verify_py" ]; then\n'
        "      echo \"[pre-push] refused: master push verifier (agents_remember.cli.verify_master_push) is unavailable (python not found: '${verify_py:-none}'). Run runtime_install first before pushing a master branch.\" >&2\n"
        "      exit 2\n"
        "    fi\n"
        '    if ! "$verify_py" -c "import agents_remember.cli.verify_master_push" >/dev/null 2>&1; then\n'
        "      installed_ver=\"$(\"$verify_py\" -c \"import agents_remember; print(getattr(agents_remember, '__version__', 'unknown'))\" 2>/dev/null || printf 'not-installed')\"\n"
        '      echo "[pre-push] refused: master push verifier (agents_remember.cli.verify_master_push) is unavailable in $verify_py (installed agents_remember: $installed_ver). Run runtime_install first to install or upgrade Agents Remember before pushing a master branch." >&2\n'
        "      exit 2\n"
        "    fi\n"
        "    checked_verifier=1\n"
        "  fi\n"
        "\n"
        '  "$verify_py" -m agents_remember.cli.verify_master_push \\\n'
        '    --repo "$repo_root" \\\n'
        '    --branch "$target_branch" \\\n'
        '    --commit "$local_oid" || exit $?\n'
        "done\n"
    )


def _existing_hook_state(hook_path: Path, desired: str) -> str | None:
    if not (hook_path.exists() or hook_path.is_symlink()):
        return None
    if hook_path.is_symlink():
        return "custom-hook-preserved"
    try:
        existing = hook_path.read_text(encoding="utf-8")
    except OSError:
        return "custom-hook-preserved"
    if MEMORY_PRE_PUSH_HOOK_MARKER not in existing:
        return "custom-hook-preserved"
    if existing == desired and os.access(hook_path, os.X_OK):
        return "unchanged"
    return None


def provision_memory_pre_push_hook(
    memory_root: Path,
    *,
    dry_run: bool = False,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Install or refresh the AR-managed ``pre-push`` hook in a memory repository (L92-R3)."""

    if not (memory_root / ".git").exists():
        return {"state": "not-a-git-repo", "path": None}
    git_dir_result = run_git(memory_root, ["rev-parse", "--git-common-dir"])
    if git_dir_result.returncode == 0 and git_dir_result.stdout.strip():
        raw_git_dir = Path(git_dir_result.stdout.strip())
        git_dir = raw_git_dir if raw_git_dir.is_absolute() else (memory_root / raw_git_dir)
    else:
        git_dir = memory_root / ".git"
    hook_path = git_dir / "hooks" / "pre-push"
    desired = _memory_pre_push_hook_script(python_executable or sys.executable)
    preserved = _existing_hook_state(hook_path, desired)
    if preserved is not None:
        return {"state": preserved, "path": hook_path.as_posix()}
    if dry_run:
        return {"state": "would-install", "path": hook_path.as_posix()}
    hook_path.parent.mkdir(parents=True, exist_ok=True)
    hook_path.write_text(desired, encoding="utf-8")
    os.chmod(hook_path, 0o755)
    return {"state": "installed", "path": hook_path.as_posix()}


def _maybe_provision_hook(
    git: dict[str, Any], memory_root: Path, *, initialize_git: bool, dry_run: bool
) -> None:
    if initialize_git and (memory_root / ".git").exists():
        git["prePushHook"] = provision_memory_pre_push_hook(memory_root, dry_run=dry_run)


def _holds_legacy_memory(memory_root: Path) -> bool:
    """Whether an existing memory root already holds unconverted content.

    Such a root is converted by the conversion command or a crossing sync, never marked: writing
    the marker beside legacy cards would make the old format be read as the new one.
    """

    if (memory_root / LEGACY_DATABASE_NAME).exists():
        return True
    onboarding = memory_root / "onboarding"
    return onboarding.is_dir() and any(path.is_file() for path in onboarding.rglob("*.md"))


def _normalize_initial_branch(value: str) -> str:
    """One explicit local branch name, or a refusal naming the value.

    The value becomes a Git ref and a branch-name argument, so it is narrowed here rather
    than handed to ``git``: a leading ``refs/heads/`` is accepted because that is how the
    recorded authority is spelled elsewhere, and anything that is not a plain local branch
    name is refused.
    """

    normalized = value.strip().removeprefix("refs/heads/")
    if not normalized or normalized == "HEAD" or normalized.startswith("refs/"):
        raise ValueError(f"initial_branch must name one local branch; got {value!r}")
    if normalized.startswith("-") or any(character.isspace() for character in normalized):
        raise ValueError(f"initial_branch must name one local branch; got {value!r}")
    return normalized


def _code_repository_branch(code_repository_root: Path) -> str | None:
    """The code repository's current checked-out branch, or ``None`` for "no branch".

    ``None`` covers three real situations the caller must not guess past: a detached
    checkout, a configured code-repository path that does not exist yet, and a path that
    is not a Git checkout at all. In every one of them the honest answer is that there is
    no branch to inherit, and the caller then requires an explicit answer.
    """

    if not (code_repository_root / ".git").exists():
        return None
    symbolic = run_git(code_repository_root, ["symbolic-ref", "--quiet", "--short", "HEAD"])
    branch = symbolic.stdout.strip()
    return branch if symbolic.returncode == 0 and branch else None


def _resolved_initial_branch(
    code_repository_root: Path, requested: str | None
) -> tuple[str | None, str]:
    """The branch the memory repository is founded on, with where the answer came from."""

    if requested is not None:
        return _normalize_initial_branch(requested), "explicit"
    inherited = _code_repository_branch(code_repository_root)
    if inherited is None:
        return None, "unresolved"
    return inherited, "code-repository-current-branch"


def _create_missing_dirs(paths: list[Path], *, dry_run: bool) -> list[str]:
    created: list[str] = []
    for path in paths:
        if path.exists():
            continue
        created.append(path.as_posix())
        if not dry_run:
            path.mkdir(parents=True, exist_ok=True)
    return created


def _create_missing_files(files: dict[Path, str], *, dry_run: bool) -> list[str]:
    created: list[str] = []
    for path, content in files.items():
        if path.exists():
            continue
        created.append(path.as_posix())
        if not dry_run:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    return created


def _record_default_branch(memory_root: Path, branch: str) -> Any:
    return run_git(memory_root, ["config", "--local", DEFAULT_BRANCH_CONFIG_KEY, branch])


def _existing_unborn_refusal(git: dict[str, Any], branch: str) -> dict[str, Any]:
    git.update(
        {
            "repairAttempted": True,
            "returncode": 1,
            "stderr": (
                "existing unborn memory repository does not own the expected memory_init "
                f"branch refs/heads/{branch}"
            ),
        }
    )
    return git


def _repair_unborn_memory_repository(
    memory_root: Path, symbolic: Any, local_heads: Any, branch: str
) -> dict[str, Any]:
    """Make an existing empty repository own ``branch`` exactly, or report why not.

    Two things have to hold before this is the repository ``memory_init`` minted: HEAD is
    symbolic on exactly the expected branch, and no local branch exists yet. A repository
    that already carries refs is refused rather than repaired — it is not in the unborn
    state this path is for.
    """

    git: dict[str, Any] = {"requested": True, "ran": False}
    if local_heads.returncode != 0 or local_heads.stdout.strip():
        return _existing_unborn_refusal(git, branch)
    ref = f"refs/heads/{branch}"
    if symbolic.returncode != 0:
        return _existing_unborn_refusal(git, branch)
    if symbolic.stdout.strip() != ref:
        # The repository exists but is empty on another branch. Moving HEAD is mechanical
        # and loses no content here (there is none), and it is the difference between a
        # fresh `git init` and a half-created one. Only the unborn state is entered.
        moved = run_git(memory_root, ["symbolic-ref", "HEAD", ref])
        if moved.returncode != 0:
            return _existing_unborn_refusal(git, branch)
        git["headRepointed"] = f"{symbolic.stdout.strip()} -> {ref}"
    authority = _record_default_branch(memory_root, branch)
    git.update(
        {
            "repairAttempted": True,
            "returncode": authority.returncode,
            "stdout": authority.stdout,
            "stderr": authority.stderr,
        }
    )
    return git


def _git_init_result(
    memory_root: Path,
    *,
    initial_branch: str | None,
    dry_run: bool,
    initialize_git: bool,
) -> dict[str, Any]:
    git: dict[str, Any] = {"requested": initialize_git, "ran": False}
    if initial_branch is None:
        git.update(
            {
                "returncode": 1,
                "stderr": (
                    "memory_init needs the initial branch of the memory repository: pass "
                    "initial_branch, or call it from a code repository whose checked-out "
                    "branch can supply the default"
                ),
            }
        )
        return git
    git["initialBranch"] = initial_branch
    if not initialize_git:
        return git
    if dry_run:
        git["planned"] = True
        return git
    if (memory_root / ".git").exists():
        head = run_git(memory_root, ["rev-parse", "--verify", "HEAD"])
        if head.returncode == 0:
            return git
        symbolic = run_git(memory_root, ["symbolic-ref", "--quiet", "HEAD"])
        local_heads = run_git(
            memory_root,
            ["for-each-ref", "--format=%(refname)", "refs/heads"],
        )
        return _repair_unborn_memory_repository(memory_root, symbolic, local_heads, initial_branch)
    # Through the one runner so GIT_DIR is stripped: `git init` honours GIT_DIR over
    # its cwd, so an inherited one would initialise the repository somewhere else
    # entirely and then report success for a memory root that never became a repo.
    result = run_git(memory_root, ["init", "-b", initial_branch])
    if result.returncode == 0:
        authority = _record_default_branch(memory_root, initial_branch)
        if authority.returncode != 0:
            result = authority
    git.update(
        {
            "ran": True,
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        }
    )
    return git


def _memory_layout_plan(memory_root: Path, repo_id: str) -> tuple[list[Path], dict[Path, str], str]:
    paths = [
        memory_root,
        memory_root / "system",
        memory_root / "onboarding",
        memory_root / "docs",
    ]
    files = {
        memory_root / "system" / "settings.md": f"# {repo_id} Memory Settings\n",
        memory_root / "system" / "tools.md": f"# {repo_id} Memory Tools\n",
        memory_root / "system" / "sources.md": f"# {repo_id} Sources\n",
    }
    marker = memory_root.joinpath(*LAYOUT_MARKER_RELATIVE)
    if marker.exists():
        layout = "present"
    elif _holds_legacy_memory(memory_root):
        layout = "unconverted-existing-memory"
    elif (memory_root / ".git").exists():
        # An existing repository is repaired, never re-founded: it crosses into the text format
        # through the conversion or a crossing sync, not by an initializer writing its marker.
        layout = "existing-repository-unchanged"
    else:
        layout = "created"
        paths.append(marker.parent)
        files[marker] = LAYOUT_MARKER_TEXT
        files[memory_root / ".gitignore"] = BRIEFS_IGNORE_TEXT
    return paths, files, layout


def initialize_memory(
    config: McpRuntimeConfig,
    *,
    repo_id: str,
    dry_run: bool = False,
    initialize_git: bool = True,
    initial_branch: str | None = None,
) -> dict[str, Any]:
    """Scaffold a repository's memory root, founded on one named branch.

    ``initial_branch`` names the code branch the memory is the foundation *of* — the
    branch memory content will be verified against. Omitted, it defaults to the code
    repository's currently checked-out branch; when neither is available the call refuses
    instead of inventing ``main``, because the branch it records is the authority baseline
    adoption and every later worktree entry point compare against.
    """

    repo = config.repositories.get(repo_id)
    if repo is None:
        allowed = ", ".join(config.allowed_repo_ids) or "<none>"
        raise ValueError(f"repo_id {repo_id!r} is not allowed by MCP settings; allowed: {allowed}")
    if repo.memory_root is None:
        raise ValueError(f"repo_id {repo_id!r} does not have an external memory root")

    if not config.coordination_root.is_dir():
        raise ValueError(
            f"coordination root {config.coordination_root.as_posix()} does not exist or is not "
            f"a directory, so repo_id {repo_id!r} has no workspace to initialize memory in; "
            "run runtime_install to create the coordinator scaffold first (the "
            "install and onboarding guide in docs/getting-started.md owns that sequence)"
        )

    resolved_branch, branch_source = _resolved_initial_branch(repo.path, initial_branch)
    memory_root = repo.memory_root
    paths, files, layout = _memory_layout_plan(memory_root, repo_id)

    created_dirs = _create_missing_dirs([memory_root], dry_run=dry_run)
    git = _git_init_result(
        memory_root,
        initial_branch=resolved_branch,
        dry_run=dry_run,
        initialize_git=initialize_git,
    )
    if git.get("returncode", 0) != 0:
        return {
            "ok": False,
            "operation": "memory_init",
            "repoId": repo_id,
            "memoryRoot": memory_root.as_posix(),
            "initialBranch": resolved_branch,
            "initialBranchSource": branch_source,
            "createdDirs": created_dirs,
            "createdFiles": [],
            # Nothing was written, so a marker this run would have created was not (L24 nit).
            "layoutMarker": "not-created" if layout == "created" else layout,
            "git": git,
        }

    created_dirs.extend(_create_missing_dirs(paths[1:], dry_run=dry_run))
    created_files = _create_missing_files(files, dry_run=dry_run)
    if layout == "created" and not dry_run:
        ignore_briefs(memory_root)
    _maybe_provision_hook(git, memory_root, initialize_git=initialize_git, dry_run=dry_run)

    result: dict[str, Any] = {
        "ok": True,
        "operation": "memory_init",
        "repoId": repo_id,
        "dryRun": dry_run,
        "memoryRoot": memory_root.as_posix(),
        "initialBranch": resolved_branch,
        "initialBranchSource": branch_source,
        "createdDirs": created_dirs,
        "createdFiles": created_files,
        "layoutMarker": layout,
        "git": git,
    }
    if layout == "unconverted-existing-memory":
        # The initializer never marks legacy content (marking it would read the old format as
        # the new one); the root converts first (MIK-R46 rule 6).
        result["nextStep"] = (
            "this memory root is unconverted (no knowledge/layout.json): convert first with "
            "`agents-remember knowledge-convert MEMORY_ROOT --code CODE_REPOSITORY` "
            "(MIK-R46 rule 6)"
        )
    return result
