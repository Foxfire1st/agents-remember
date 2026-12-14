"""Pure read-only pre-push verifier for series master branches (L92-R3).

Invoked by code-repository ``.githooks/pre-push`` and provisioned memory-repository
``hooks/pre-push`` via ``python -m agents_remember.cli.verify_master_push`` (never added to
``build_parser()`` so the public CLI surface stays invariant).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from agents_remember.kernel.primitives.mcp_settings_location import mcp_settings_path
from agents_remember.kernel.primitives.user_settings_location import UserSettingsLocationError
from agents_remember.worktrees.modules.quality.master_full_check import (
    MASTER_PUSH_UNATTESTED_CODE,
    verify_master_push_target,
)


def _env_coordination_root() -> Path | None:
    env_root = os.environ.get("AR_COORDINATION_ROOT", "").strip()
    if not env_root:
        return None
    candidate = Path(env_root)
    return candidate if candidate.is_dir() else None


def _infer_coordination_root(repo_path: Path) -> Path | None:
    resolved = repo_path.resolve()
    for parent in (resolved, *resolved.parents):
        if parent.name in {"memory-repos", "worktrees"} and (parent.parent / "tasks").is_dir():
            return parent.parent
        sibling = parent / "ar-coordination"
        if sibling.is_dir() and (sibling / "tasks").is_dir():
            return sibling
    return None


def _read_settings_json(path: Path) -> tuple[Path | None, dict[str, Path | None] | None]:
    """Read coordinationRoot and certificationProfile paths directly (pure read-only, no mutation)."""

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    if not isinstance(raw, dict):
        return None, None
    coord_raw = raw.get("coordinationRoot")
    coord = Path(coord_raw) if isinstance(coord_raw, str) and coord_raw else None
    if coord is not None and (not coord.is_absolute() or not coord.is_dir()):
        coord = None
    repos_raw = raw.get("repositories")
    profiles: dict[str, Path | None] | None = None
    if isinstance(repos_raw, dict):
        profiles = {}
        for repo_id, entry in repos_raw.items():
            if not isinstance(repo_id, str) or not isinstance(entry, dict):
                continue
            prof = entry.get("certificationProfile")
            profiles[repo_id] = Path(prof) if isinstance(prof, str) and prof else None
    return coord, profiles


def _settings_file_candidate(config_path: Path | None) -> Path | None:
    if config_path is not None:
        return config_path
    env_cfg = os.environ.get("AGENTS_REMEMBER_CONFIG", "").strip()
    if env_cfg:
        return Path(env_cfg)
    try:
        discovered = mcp_settings_path()
    except UserSettingsLocationError:
        return None
    return discovered if discovered.is_file() else None


def _resolve_runtime_inputs(
    repo_path: Path,
    *,
    config_path: Path | None,
    coordination_root: Path | None,
) -> tuple[Path | None, dict[str, Path | None] | None]:
    cfg_coord: Path | None = None
    profiles: dict[str, Path | None] | None = None
    settings_file = _settings_file_candidate(config_path)
    if settings_file is not None:
        cfg_coord, profiles = _read_settings_json(settings_file)
    resolved_root = (
        coordination_root
        or _env_coordination_root()
        or cfg_coord
        or _infer_coordination_root(repo_path)
    )
    return resolved_root, profiles


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agents_remember.cli.verify_master_push",
        description="Verify that a pushed series master commit has a matching pre-PR attestation.",
    )
    parser.add_argument("--repo", required=True, type=Path, help="Repository root being pushed.")
    parser.add_argument("--branch", required=True, help="Local or remote branch name being pushed.")
    parser.add_argument("--commit", required=True, help="Exact local commit OID being pushed.")
    parser.add_argument(
        "--coordination-root",
        type=Path,
        default=None,
        help="Optional coordination root override.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional MCP runtime settings JSON path.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    return parser


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    if payload.get("ok"):
        return
    reason = payload.get("reason") or payload.get("error") or "master push attestation required"
    remedy = payload.get("remedy")
    msg = f"[pre-push] refused ({payload.get('code', MASTER_PUSH_UNATTESTED_CODE)}): {reason}"
    if remedy:
        msg += f"\n[pre-push] run: {remedy}"
    print(msg, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        coordination_root, profiles = _resolve_runtime_inputs(
            args.repo,
            config_path=args.config,
            coordination_root=args.coordination_root,
        )
        if coordination_root is None:
            payload: dict[str, Any] = {
                "ok": False,
                "enforced": True,
                "code": MASTER_PUSH_UNATTESTED_CODE,
                "reason": (
                    "cannot resolve AR coordination root while verifying master branch push; "
                    "pass --coordination-root/--config or run runtime_install first"
                ),
            }
            _emit(payload, as_json=args.as_json)
            return 2
        result = verify_master_push_target(
            args.repo,
            args.branch,
            args.commit,
            coordination_root=coordination_root,
            certification_profiles=profiles,
        )
    except (OSError, RuntimeError, ValueError) as error:
        _emit(
            {
                "ok": False,
                "enforced": True,
                "code": MASTER_PUSH_UNATTESTED_CODE,
                "reason": str(error),
            },
            as_json=args.as_json,
        )
        return 2
    _emit(result, as_json=args.as_json)
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
