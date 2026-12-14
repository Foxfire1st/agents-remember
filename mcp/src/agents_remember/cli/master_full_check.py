"""Standalone producer CLI for pre-PR master full-check attestations (L92-R3).

Invoked explicitly via ``python -m agents_remember.cli.master_full_check`` (never added to
``build_parser()`` so the public CLI surface stays invariant). Runs MIK-R09 and, when
``orchestration.qualityGate.masterFullCheck`` is enabled, Dagger full mode inside an
isolated checkout, retaining certifying artifacts and writing an atomic attestation under
``outside_scratch.root/master-full-check/``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Literal, cast

from agents_remember.application.worktree_services import build_default_worktree_services
from agents_remember.kernel.primitives.mcp_settings_location import mcp_settings_path
from agents_remember.kernel.primitives.user_settings_location import UserSettingsLocationError
from agents_remember.worktrees.modules.quality.master_full_check import (
    MasterFullCheckError,
    produce_master_full_check,
)
from agents_remember.worktrees.services import bind_worktree_services
from agents_remember.worktrees.worktree_contract import ContractError, load_contract

ReleaseIntent = Literal["final", "checkpoint"]


def _profile_from_settings(config_path: Path | None, repo_name: str) -> Path | None:
    target = config_path
    if target is None:
        env_cfg = os.environ.get("AGENTS_REMEMBER_CONFIG", "").strip()
        if env_cfg:
            target = Path(env_cfg)
        else:
            try:
                discovered = mcp_settings_path()
            except UserSettingsLocationError:
                return None
            target = discovered if discovered.is_file() else None
    if target is None:
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    repos = raw.get("repositories") if isinstance(raw, dict) else None
    entry = repos.get(repo_name) if isinstance(repos, dict) else None
    prof = entry.get("certificationProfile") if isinstance(entry, dict) else None
    return Path(prof) if isinstance(prof, str) and prof else None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agents_remember.cli.master_full_check",
        description="Run master pre-PR full check (MIK-R09 + optional isolated Dagger full mode) and write attestation.",
    )
    parser.add_argument(
        "--contract",
        required=True,
        type=Path,
        help="Path to the series series-contract.md.",
    )
    parser.add_argument(
        "--intent",
        choices=("final", "checkpoint"),
        default=None,
        help="Optional explicit release intent override ('final' or 'checkpoint').",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional MCP runtime settings JSON path (falls back to user config discovery).",
    )
    parser.add_argument(
        "--certification-profile",
        type=Path,
        default=None,
        help="Optional certification profile override when --config does not name one.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    return parser


def _emit(payload: dict[str, Any], *, as_json: bool, ok: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return
    stream = sys.stdout if ok else sys.stderr
    if ok:
        print(
            f"[master-full-check] ok mode={payload.get('mode')} "
            f"intent={payload.get('releaseIntent')} "
            f"attestation={payload.get('attestationPath')}",
            file=stream,
        )
    else:
        print(
            f"[master-full-check] refused ({payload.get('code')}): {payload.get('error')}",
            file=stream,
        )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    bind_worktree_services(build_default_worktree_services())
    try:
        contract = load_contract(args.contract)
        profile = args.certification_profile or _profile_from_settings(
            args.config, contract.repo_name
        )
        requested_intent = cast(ReleaseIntent | None, args.intent)
        result = produce_master_full_check(
            contract,
            repository_id=contract.repo_name,
            certification_profile=profile,
            requested_intent=requested_intent,
        )
    except (MasterFullCheckError, ContractError, OSError, RuntimeError, ValueError) as error:
        code = error.code if isinstance(error, MasterFullCheckError) else "master-full-check-error"
        _emit({"ok": False, "code": code, "error": str(error)}, as_json=args.as_json, ok=False)
        return 2
    _emit(result, as_json=args.as_json, ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
