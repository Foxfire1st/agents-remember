"""Offline unit E2E suite covering all five formal-verification workflows deterministically."""

from __future__ import annotations

from pathlib import Path

import pytest
from fv3_r06_e2e_support import (
    FormalRunnerHandle,
    assert_blocking_gate_and_developer_exception,
    assert_premise_change_reopens_while_bend_passes,
    assert_shared_guarantee_evidence_parity,
    assert_workflow_a_in_development,
    assert_workflow_b_later_proof_after_disposal,
    make_offline_runner,
)


@pytest.fixture(scope="module")
def offline_runner(tmp_path_factory: pytest.TempPathFactory) -> FormalRunnerHandle:
    return make_offline_runner(tmp_path_factory.mktemp("fv3-r06-offline-bend2"))


def test_offline_workflow_a_in_development_proof(
    tmp_path: Path, offline_runner: FormalRunnerHandle
) -> None:
    assert_workflow_a_in_development(tmp_path, offline_runner)


def test_offline_workflow_b_later_proof_after_workspace_disposal(
    tmp_path: Path, offline_runner: FormalRunnerHandle
) -> None:
    assert_workflow_b_later_proof_after_disposal(tmp_path, offline_runner)


def test_offline_premise_change_reopens_claim_while_bend_still_checks(
    tmp_path: Path, offline_runner: FormalRunnerHandle
) -> None:
    assert_premise_change_reopens_while_bend_passes(tmp_path, offline_runner)


def test_offline_blocking_gate_and_developer_authorized_formal_exception(
    tmp_path: Path, offline_runner: FormalRunnerHandle
) -> None:
    assert_blocking_gate_and_developer_exception(tmp_path, offline_runner)


def test_offline_shared_guarantee_evidence_parity_across_reader_and_review(
    tmp_path: Path, offline_runner: FormalRunnerHandle
) -> None:
    assert_shared_guarantee_evidence_parity(tmp_path, offline_runner)
