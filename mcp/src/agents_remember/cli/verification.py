"""CLI adapter for ``agents-remember verification {readiness, manifest, bootstrap, check}``."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from agents_remember.application.verification import (
    VerificationBootstrapRequest,
    VerificationCheckRequest,
    verification_bootstrap,
    verification_check,
    verification_manifest_payload,
    verification_readiness,
)
from agents_remember.errors import AgentsRememberError
from agents_remember.memory_quality.verification import DEFAULT_BOOTSTRAP_TIMEOUT_SECONDS
from agents_remember.models.knowledge_files.formal import FormalRunnerRole
from agents_remember.models.verification import DEFAULT_VERIFICATION_TIMEOUT_SECONDS

VerificationAction = Literal["readiness", "manifest", "bootstrap", "check"]


@dataclass(frozen=True)
class VerificationCliArgs:
    """Typed CLI arguments converted at the command boundary."""

    action: VerificationAction
    cache_dir: Path | None
    as_json: bool
    force: bool = False
    timeout: float | None = None
    package: Path | None = None
    memory_root: Path | None = None
    entrypoint: str | None = None
    negative_control: Path | None = None
    runner_role: FormalRunnerRole = "curator"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="verification_action", required=True)

    readiness = sub.add_parser(
        "readiness",
        help="Check local pinned Bend2 + BendTT readiness and receipt integrity (read-only).",
    )
    readiness.add_argument(
        "--cache-dir",
        default=None,
        help="Override AR_VERIFICATION_CACHE directory.",
    )
    readiness.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    manifest = sub.add_parser(
        "manifest",
        help="Print the packaged offline Bend2 + Lean verification toolchain manifest.",
    )
    manifest.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    bootstrap = sub.add_parser(
        "bootstrap",
        help="Explicitly download, verify, compile bendtt, and smoke-test the pinned toolchain.",
    )
    bootstrap.add_argument(
        "--cache-dir",
        default=None,
        help="Override AR_VERIFICATION_CACHE directory.",
    )
    bootstrap.add_argument(
        "--force",
        action="store_true",
        help="Re-download, rebuild, and re-verify even when the cache is already ready.",
    )
    bootstrap.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_BOOTSTRAP_TIMEOUT_SECONDS,
        help="Per-step compilation/smoke timeout in seconds.",
    )
    bootstrap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    check = sub.add_parser(
        "check",
        help="Run the isolated read-only 2-subprocess Bend2 + BendTT checker on a package.",
    )
    check.add_argument(
        "package",
        help="Path to a PPK-*.json record, a .bend file, or a proof package directory.",
    )
    check.add_argument(
        "--memory-root",
        default=None,
        help="Explicit memory repository root when checking a PPK-*.json outside its repo layout.",
    )
    check.add_argument(
        "--entrypoint",
        default=None,
        help="Entrypoint relative path when checking a directory containing multiple .bend files.",
    )
    check.add_argument(
        "--negative-control",
        default=None,
        help="Path to a false-control .bend file, PPK-*.json, or directory requiring proof rejection.",
    )
    check.add_argument(
        "--runner-role",
        choices=("curator", "worker", "ci"),
        default="curator",
        help="Role recorded on FormalRunEvidence.runnerRole (default: curator).",
    )
    check.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_VERIFICATION_TIMEOUT_SECONDS,
        help="Per-subprocess timeout in seconds.",
    )
    check.add_argument(
        "--cache-dir",
        default=None,
        help="Override AR_VERIFICATION_CACHE directory.",
    )
    check.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")


def _opt_path(raw: object) -> Path | None:
    return None if raw is None else Path(str(raw)).expanduser()


def _parse_args(args: argparse.Namespace) -> VerificationCliArgs:
    return VerificationCliArgs(
        action=cast(VerificationAction, str(args.verification_action)),
        cache_dir=_opt_path(getattr(args, "cache_dir", None)),
        as_json=bool(getattr(args, "as_json", False)),
        force=bool(getattr(args, "force", False)),
        timeout=getattr(args, "timeout", None),
        package=_opt_path(getattr(args, "package", None)),
        memory_root=_opt_path(getattr(args, "memory_root", None)),
        entrypoint=getattr(args, "entrypoint", None),
        negative_control=_opt_path(getattr(args, "negative_control", None)),
        runner_role=cast(FormalRunnerRole, str(getattr(args, "runner_role", "curator"))),
    )


def _emit_json(payload: dict[str, object]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _run_manifest(parsed: VerificationCliArgs) -> int:
    payload = verification_manifest_payload()
    if parsed.as_json:
        _emit_json(payload)
    else:
        print(
            f"resolutionId={payload['resolutionId']} engine={payload['engine']} "
            f"platform={payload['platform']}"
        )
    return 0


def _run_readiness(parsed: VerificationCliArgs) -> int:
    report = verification_readiness(cache_root=parsed.cache_dir)
    if parsed.as_json:
        _emit_json(report.to_payload())
    else:
        print(
            f"status={report.status} ready={str(report.ready).lower()} "
            f"resolutionId={report.resolutionId} detail={report.detail}"
        )
    return 0 if report.ready else 1


def _run_bootstrap(parsed: VerificationCliArgs) -> int:
    boot = verification_bootstrap(
        VerificationBootstrapRequest(
            cache_root=parsed.cache_dir,
            force=parsed.force,
            timeout_seconds=(
                DEFAULT_BOOTSTRAP_TIMEOUT_SECONDS if parsed.timeout is None else parsed.timeout
            ),
        )
    )
    if parsed.as_json:
        _emit_json(boot.to_payload())
    else:
        print(
            f"status={boot.status} ok={str(boot.ok).lower()} "
            f"resolutionId={boot.resolutionId} detail={boot.detail}"
        )
    return 0 if boot.ok else 1


def _run_check(parsed: VerificationCliArgs) -> int:
    if parsed.package is None:
        print("verification check error: missing package path", file=sys.stderr)
        return 2
    result = verification_check(
        VerificationCheckRequest(
            package_path=parsed.package,
            memory_root=parsed.memory_root,
            entrypoint=parsed.entrypoint,
            negative_control_path=parsed.negative_control,
            runner_role=parsed.runner_role,
            timeout_seconds=(
                DEFAULT_VERIFICATION_TIMEOUT_SECONDS if parsed.timeout is None else parsed.timeout
            ),
            cache_root=parsed.cache_dir,
        )
    )
    if parsed.as_json:
        _emit_json(result.to_payload())
    else:
        print(
            f"status={result.status} ok={str(result.ok).lower()} "
            f"resolutionId={result.resolutionId} detail={result.detail}"
        )
    return 0 if result.ok else 1


_HANDLERS = {
    "manifest": _run_manifest,
    "readiness": _run_readiness,
    "bootstrap": _run_bootstrap,
    "check": _run_check,
}


def run(args: argparse.Namespace) -> int:
    parsed = _parse_args(args)
    handler = _HANDLERS.get(parsed.action)
    if handler is None:
        return 2
    try:
        return handler(parsed)
    except AgentsRememberError as error:
        print(f"verification {parsed.action} error: {error}", file=sys.stderr)
        return 1


__all__ = ["VerificationCliArgs", "add_arguments", "run"]
