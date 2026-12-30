"""Exhaustive unit proofs for pure zero-IO ``sync_activation_policy.py`` claims (B1-B3).

Mirrors the formal verification claims over finite typed observations with zero Git or
filesystem I/O, using Cartesian sweeps across the complete finite domains.
"""

from __future__ import annotations

import itertools
import unittest

from agents_remember.worktrees.activation.sync_activation_policy import (
    ActivationState,
    AdoptedMergeAdmission,
    AdoptedMergeObservation,
    CancelSyncResultState,
    IncompleteSeriesLag,
    IncompleteSeriesObservation,
    SeriesCancelReleaseAction,
    SeriesCancelReleaseObservation,
    SyncPlanKind,
    SyncSideKind,
    activation_state_from_str,
    can_clear_validation_refusal,
    cancel_sync_result_state_from_str,
    classify_incomplete_series_lag,
    evaluate_adopted_merge_admission,
    evaluate_series_cancel_release,
    format_incomplete_series_summary,
    sync_plan_kind_from_str,
    sync_side_kind_from_str,
)

_RELEASABLE = frozenset(
    {
        CancelSyncResultState.SYNC_CANCELLED,
        CancelSyncResultState.SYNC_CANCELLED_NO_AUTHORITY,
        CancelSyncResultState.SYNC_RESOLUTION_NOT_ACTIVE,
        CancelSyncResultState.SYNC_ALREADY_COMPLETED,
    }
)


class SyncActivationPolicyCancelReleaseTests(unittest.TestCase):
    """Claim 1 (B2): safe ``reconciling -> vacant`` series cancel release."""

    def test_series_cancel_release_exhaustive(self) -> None:
        bools = (False, True)
        for (
            activation_state,
            exact_owner,
            sync_state,
            active_tx,
            active_pins,
            orphaned_work,
            unresolved_conflict,
        ) in itertools.product(
            ActivationState,
            bools,
            CancelSyncResultState,
            bools,
            bools,
            bools,
            bools,
        ):
            obs = SeriesCancelReleaseObservation(
                activation_state=activation_state,
                exact_selected_owner=exact_owner,
                sync_result_state=sync_state,
                has_active_transaction=active_tx,
                has_active_pins=active_pins,
                has_orphaned_work=orphaned_work,
                has_unresolved_conflict=unresolved_conflict,
            )
            action = evaluate_series_cancel_release(obs)
            expected_release = (
                activation_state is ActivationState.RECONCILING
                and exact_owner
                and sync_state in _RELEASABLE
                and not active_tx
                and not active_pins
                and not orphaned_work
                and not unresolved_conflict
            )
            self.assertIs(
                action,
                SeriesCancelReleaseAction.RELEASE_TO_VACANT
                if expected_release
                else SeriesCancelReleaseAction.KEEP_STATE,
            )
            if unresolved_conflict or active_pins or active_tx or orphaned_work or not exact_owner:
                self.assertIs(action, SeriesCancelReleaseAction.KEEP_STATE)


class SyncActivationPolicyAdoptedMergeTests(unittest.TestCase):
    """Claim 2 (B3): adopted-merge validation soundness and validationRefusal protection."""

    def test_adopted_merge_admission_exhaustive(self) -> None:
        bools = (False, True)
        for (
            side,
            plan,
            parents_match,
            mem_valid,
            tracked_ledger,
            conflict_markers,
            code_verified,
            hooks_runnable,
        ) in itertools.product(
            SyncSideKind,
            SyncPlanKind,
            bools,
            bools,
            bools,
            bools,
            bools,
            bools,
        ):
            obs = AdoptedMergeObservation(
                side=side,
                plan=plan,
                parents_match_admitted=parents_match,
                memory_validator_passed=mem_valid,
                memory_has_tracked_ledger=tracked_ledger,
                memory_has_conflict_markers=conflict_markers,
                code_commit_check_verified=code_verified,
                hooks_runnable=hooks_runnable,
            )
            admission = evaluate_adopted_merge_admission(obs)
            clears_refusal = can_clear_validation_refusal(obs)

            if not parents_match:
                self.assertIs(admission, AdoptedMergeAdmission.REFUSE_PARENT_MISMATCH)
                self.assertFalse(clears_refusal)
                continue

            if side is SyncSideKind.MEMORY and plan is SyncPlanKind.MERGE:
                admitted = mem_valid and not tracked_ledger and not conflict_markers
                self.assertEqual(admission is AdoptedMergeAdmission.ADMIT_COMPLETED, admitted)
                self.assertEqual(clears_refusal, admitted)
                if tracked_ledger:
                    self.assertIs(admission, AdoptedMergeAdmission.REFUSE_MEMORY_TRACKED_LEDGER)
                elif conflict_markers:
                    self.assertIs(admission, AdoptedMergeAdmission.REFUSE_MEMORY_CONFLICT_MARKERS)
                elif not mem_valid:
                    self.assertIs(admission, AdoptedMergeAdmission.REFUSE_MEMORY_VALIDATION)
            elif side is SyncSideKind.MEMORY and plan is SyncPlanKind.FAST_FORWARD:
                self.assertEqual(admission is AdoptedMergeAdmission.ADMIT_COMPLETED, mem_valid)
                self.assertEqual(clears_refusal, mem_valid)
            elif side is SyncSideKind.CODE and plan is SyncPlanKind.MERGE:
                expected_admit = (not hooks_runnable) or code_verified
                self.assertEqual(admission is AdoptedMergeAdmission.ADMIT_COMPLETED, expected_admit)
                self.assertFalse(clears_refusal)
                if not expected_admit:
                    self.assertIs(admission, AdoptedMergeAdmission.REFUSE_CODE_COMMIT_CHECK)
            else:
                self.assertIs(admission, AdoptedMergeAdmission.ADMIT_COMPLETED)
                self.assertEqual(clears_refusal, side is SyncSideKind.MEMORY)


class SyncActivationPolicyIncompleteSummaryTests(unittest.TestCase):
    """B1: accurate lag classification and summary formatting + string coercions."""

    def test_incomplete_series_summary_exhaustive(self) -> None:
        bools = (False, True)
        for code_lags, external, mem_lags, repo_default in itertools.product(bools, repeat=4):
            obs = IncompleteSeriesObservation(
                code_base_lags=code_lags,
                external_memory=external,
                memory_base_lags=mem_lags,
                sync_source_repository_default=repo_default,
            )
            lag = classify_incomplete_series_lag(obs)
            summary = format_incomplete_series_summary(obs)
            effective_mem_lags = external and mem_lags

            if code_lags and effective_mem_lags:
                self.assertIs(lag, IncompleteSeriesLag.BOTH)
                self.assertIn("code and external-memory bases", summary)
                self.assertIn("without sync_source", summary)
                self.assertIn("merge-memory", summary)
            elif code_lags:
                self.assertIs(lag, IncompleteSeriesLag.CODE_ONLY)
                self.assertIn("code base", summary)
                self.assertNotIn("external-memory", summary)
                self.assertIn("without sync_source", summary)
            elif effective_mem_lags:
                self.assertIs(lag, IncompleteSeriesLag.MEMORY_ONLY)
                self.assertIn("external-memory base", summary)
                self.assertNotIn("code and external-memory", summary)
                self.assertIn("without sync_source", summary)
                self.assertIn("merge-memory", summary)
            else:
                self.assertIs(lag, IncompleteSeriesLag.NONE)
                self.assertIn("already matches", summary)

            if lag is not IncompleteSeriesLag.NONE:
                if repo_default:
                    self.assertIn("repository-default", summary)
                else:
                    self.assertNotIn("repository-default", summary)

    def test_string_coercion_helpers(self) -> None:
        self.assertIs(activation_state_from_str("vacant"), ActivationState.VACANT)
        self.assertIs(activation_state_from_str("reconciling"), ActivationState.RECONCILING)
        self.assertIs(activation_state_from_str("active"), ActivationState.ACTIVE)
        self.assertIs(activation_state_from_str("unknown"), ActivationState.UNREADABLE)

        self.assertIs(
            cancel_sync_result_state_from_str("sync-cancelled"),
            CancelSyncResultState.SYNC_CANCELLED,
        )
        self.assertIs(
            cancel_sync_result_state_from_str("sync-cancelled-no-authority"),
            CancelSyncResultState.SYNC_CANCELLED_NO_AUTHORITY,
        )
        self.assertIs(
            cancel_sync_result_state_from_str("sync-resolution-not-active"),
            CancelSyncResultState.SYNC_RESOLUTION_NOT_ACTIVE,
        )
        self.assertIs(
            cancel_sync_result_state_from_str("sync-already-completed"),
            CancelSyncResultState.SYNC_ALREADY_COMPLETED,
        )
        self.assertIs(
            cancel_sync_result_state_from_str("sync-operation-refused"),
            CancelSyncResultState.OTHER,
        )

        self.assertIs(sync_side_kind_from_str("code"), SyncSideKind.CODE)
        self.assertIs(sync_side_kind_from_str("memory"), SyncSideKind.MEMORY)
        self.assertIs(sync_plan_kind_from_str("already-current"), SyncPlanKind.ALREADY_CURRENT)
        self.assertIs(sync_plan_kind_from_str("fast-forward"), SyncPlanKind.FAST_FORWARD)
        self.assertIs(sync_plan_kind_from_str("skip"), SyncPlanKind.SKIP)
        self.assertIs(sync_plan_kind_from_str("merge"), SyncPlanKind.MERGE)


if __name__ == "__main__":
    unittest.main()
