"""CLI adapter: run one leaf's guided curation with a configured model backend.

    agents-remember curate --contract <series contract> --out <output directory>
        [--config <active settings file>] [--profile <profile>]

The command is the thin entrypoint of the curated pipeline. It resolves the leaf's code and
memory worktrees from the series contract, reads the active settings file, builds the
``orchestration.curatorPipeline`` profile the settings name (or their ``defaultProfile``), and
runs the four stages in process. The run writes its receipts beneath ``--out``
(``llm_calls.jsonl``, ``run_provenance.json`` and, when the handoff validates, ``handoff.json``)
and applies leaf curation updates (onboarding cards, knowledge records/history, and coherence) to
the leaf's memory worktree through the canonical in-process routes.

The command needs no tool server and no second authority. A profile that is missing, a contract
that does not parse and an absent memory worktree are refusals of the invocation; the run's own
stop words travel in its ``run_provenance.json`` receipt.

Exit status: 0 when the run closed; 1 when it stopped or failed; 2 when the invocation itself
was refused (an unreadable contract, no memory worktree, no model profile, an unreadable
settings file).
"""

from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path

from agents_remember.application.curation_pipeline.backends.factory import build_backend
from agents_remember.application.curation_pipeline.backends.preflight import run_profile_preflight
from agents_remember.application.curation_pipeline.config import (
    PipelineARSettings,
    PipelineConfig,
)
from agents_remember.application.curation_pipeline.formal_preflight import (
    evaluate_formal_preflight,
)
from agents_remember.application.curation_pipeline.lease import (
    TerminationRequested,
    acquire_curation_writer_lease,
    curation_lease_path,
    sigterm_guard,
)
from agents_remember.application.curation_pipeline.orchestrator import run_curation_pipeline
from agents_remember.application.memory_tools import require_leaf_memory_writer_scope
from agents_remember.application.worktree_services import build_default_worktree_services
from agents_remember.cli.discovery import ConfigDiscoveryError, discover_config
from agents_remember.errors import AgentsRememberError, CurationBackendError, LockCapabilityError
from agents_remember.kernel.agentic_settings import (
    AgenticSettingsError,
    load_agentic_settings,
)
from agents_remember.kernel.primitives.runtime_config import (
    ConfigError,
    McpRuntimeConfig,
    load_config,
)
from agents_remember.worktrees.services import bind_worktree_services
from agents_remember.worktrees.worktree_contract import (
    ContractError,
    WorktreeContract,
    load_contract,
)

EXIT_REFUSED = 2


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--check",
        action="store_true",
        help=(
            "Read-only pre-flight check: verify user-layer profile settings, prompt_budget(), "
            "and backend readiness without mutating any worktree."
        ),
    )
    parser.add_argument(
        "--contract",
        required=False,
        default=None,
        type=Path,
        help="The leaf's series contract; the code and memory worktrees it records are curated.",
    )
    parser.add_argument(
        "--out",
        required=False,
        default=None,
        type=Path,
        help=(
            "Directory that receives llm_calls.jsonl, run_provenance.json and, when the handoff "
            "validates, handoff.json."
        ),
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=(
            "Path to the active settings file. Omit to use the discovered settings file, "
            "whatever the current directory."
        ),
    )
    parser.add_argument(
        "--profile",
        default=None,
        help=("A named orchestration.curatorPipeline profile; omit to use its defaultProfile."),
    )


def _run_check(args: argparse.Namespace) -> int:
    try:
        runtime = _runtime(args.config)
        settings = load_agentic_settings(runtime.coordination_root, None)
        report = run_profile_preflight(settings, runtime, args.profile)
    except (
        ConfigDiscoveryError,
        ConfigError,
        AgenticSettingsError,
        CurationBackendError,
        ValueError,
    ) as error:
        print(str(error))
        return EXIT_REFUSED
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("ok") is True else 1


def run(args: argparse.Namespace) -> int:
    """Build the run's configuration and execute its four stages; the receipt is the result."""

    if getattr(args, "check", False):
        return _run_check(args)
    backend = None
    lease = None
    try:
        if args.contract is None or args.out is None:
            raise ValueError("--contract and --out are required unless --check is passed")
        runtime = _runtime(args.config)
        contract = load_contract(args.contract)
        if contract.coordination_root.resolve() != runtime.coordination_root.resolve():
            raise ValueError(
                f"series contract coordination root {contract.coordination_root.resolve()} "
                f"does not match active runtime coordination root {runtime.coordination_root.resolve()}"
            )
        memory_root = _memory_worktree(contract)
        require_leaf_memory_writer_scope(
            runtime,
            repo_id=contract.repo_name,
            contract_path=str(args.contract.resolve()),
            operation="curate",
        )
        preflight = evaluate_formal_preflight(contract)
        if preflight.refuse:
            raise ValueError(f"{preflight.detail} {preflight.next_action}")
        backend = build_backend(
            load_agentic_settings(runtime.coordination_root, contract.code_worktree),
            runtime,
            args.profile,
            verify_exclusion=True,
        )
        cfg = _pipeline_config(args, runtime, contract, memory_root)
        lease = acquire_curation_writer_lease(contract.coordination_root, memory_root)
        if lease is None:
            lease_file = curation_lease_path(contract.coordination_root, memory_root)
            raise ValueError(
                f"another guided curation writer already holds the lease for {memory_root.resolve()} "
                f"({lease_file}); wait for that run to finish before retrying"
            )
        cfg = replace(cfg, writer_lease_held=True)
    except (
        ConfigDiscoveryError,
        ConfigError,
        ContractError,
        AgenticSettingsError,
        CurationBackendError,
        LockCapabilityError,
        AgentsRememberError,
        RuntimeError,
        ValueError,
    ) as error:
        if backend is not None:
            backend.close()
        print(str(error))
        return EXIT_REFUSED
    try:
        bind_worktree_services(build_default_worktree_services())
        with sigterm_guard():
            result = run_curation_pipeline(cfg, backend=backend)
    except TerminationRequested as exc:
        if exc.run_result is not None:
            print(json.dumps(exc.run_result.to_document(), indent=2, sort_keys=True))
        else:
            print(str(exc))
        return 1
    finally:
        lease.close()
    print(json.dumps(result.to_document(), indent=2, sort_keys=True))
    return 0 if result.ok else 1


def _runtime(config_path: Path | None) -> McpRuntimeConfig:
    """The active settings this invocation reads, resolved once."""

    return load_config(config_path if config_path is not None else discover_config())


def _memory_worktree(contract: WorktreeContract) -> Path:
    """The contract's memory worktree, or the refusal that names the missing fact."""

    if contract.memory_worktree is None:
        raise ValueError(
            "the series contract records no memory worktree; pass a leaf enclosure contract "
            "whose memory worktree exists"
        )
    return contract.memory_worktree


def _pipeline_config(
    args: argparse.Namespace,
    runtime: McpRuntimeConfig,
    contract: WorktreeContract,
    memory_root: Path,
) -> PipelineConfig:
    return PipelineConfig(
        contract_path=args.contract.resolve(),
        code_root=contract.code_worktree.resolve(),
        memory_root=memory_root.resolve(),
        out_dir=args.out.resolve(),
        config_path=runtime.config_path,
        ar=PipelineARSettings(
            repo_id=contract.repo_name,
            coordination_root=runtime.coordination_root,
        ),
    )


__all__ = ["add_arguments", "run"]
