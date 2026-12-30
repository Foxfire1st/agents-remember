"""Exhaustive unit proofs for pure zero-IO ``landing_policy.py`` claims (A1-A5).

Mirrors the formal verification claims over finite typed observations with zero Git or
filesystem I/O, using ``unittest.subTest`` sweeps over the complete Cartesian domains.
"""

from __future__ import annotations

import itertools
import unittest

from agents_remember.worktrees.integration.landing_debt.landing_policy import (
    AbandonGuardAction,
    AbandonGuardObservation,
    CarryoverCommitSource,
    CheckpointGuidanceObservation,
    CheckpointRecordObservation,
    CheckpointTransitionAction,
    CloseoutState,
    ContractKind,
    DebtSidecarMatchObservation,
    GuidanceCheckpointRoute,
    IntegrationState,
    JudgedCodeSource,
    JudgedMasterCodeObservation,
    PartialLandingRowObservation,
    StaleEntriesAction,
    TipContainmentSource,
    abandon_guard_action_for,
    closeout_state_from_str,
    contract_kind_from_str,
    evaluate_abandon_guard,
    evaluate_checkpoint_guidance,
    evaluate_checkpoint_record_transition,
    evaluate_stale_entries_action,
    integration_state_from_str,
    master_can_record_final,
    partial_landing_row_acknowledges_tips,
    retirement_allows_contract_stale_entries_fallback,
    select_carryover_commit_source,
    select_judged_master_code,
    select_partial_landing_tip,
    sidecar_matches_contract_landing,
)


class LandingPolicyJudgedCodeClaimTests(unittest.TestCase):
    """Claim 1 (A1/A2): judged-code non-regression on checkpoint and post-checkpoint final."""

    def test_judged_master_code_exhaustive_non_regression(self) -> None:
        bools = (False, True)
        for (
            checkpoint,
            integration_status,
            closeout_status,
            has_closeout,
            closeout_anc,
            closeout_past,
            external,
            mem_matches,
            has_integrated,
            integrated_anc,
        ) in itertools.product(
            bools,
            IntegrationState,
            CloseoutState,
            bools,
            bools,
            bools,
            bools,
            bools,
            bools,
            bools,
        ):
            obs = JudgedMasterCodeObservation(
                checkpoint=checkpoint,
                integration_status=integration_status,
                closeout_status=closeout_status,
                has_closeout_code_commit=has_closeout,
                closeout_code_is_ancestor_of_landed=closeout_anc,
                closeout_code_strictly_past_integrated=closeout_past,
                is_external_memory=external,
                closeout_memory_matches_incoming=mem_matches,
                has_integrated_code_commit=has_integrated,
                integrated_code_is_ancestor_of_landed=integrated_anc,
            )
            chosen = select_judged_master_code(obs)
            if checkpoint:
                self.assertIs(chosen, JudgedCodeSource.INCOMING_LANDED)
            if integration_status is IntegrationState.CHECKPOINTED:
                self.assertIsNot(chosen, JudgedCodeSource.INTEGRATED_RECORDED)
            if has_integrated and not closeout_past:
                self.assertIsNot(chosen, JudgedCodeSource.CLOSEOUT_RECORDED)
            if chosen is JudgedCodeSource.CLOSEOUT_RECORDED:
                self.assertFalse(checkpoint)
                self.assertIs(closeout_status, CloseoutState.COMPLETED)
                self.assertTrue(has_closeout)
                self.assertTrue(closeout_anc)
                self.assertTrue(not has_integrated or closeout_past)
                if external:
                    self.assertTrue(mem_matches)
            if chosen is JudgedCodeSource.INTEGRATED_RECORDED:
                self.assertFalse(checkpoint)
                self.assertIs(integration_status, IntegrationState.COMPLETED)
                self.assertFalse(has_closeout)
                self.assertTrue(has_integrated)
                self.assertTrue(integrated_anc)

    def test_blocked_contract_with_stale_closeout_selects_incoming_landed(self) -> None:
        for external, mem_matches in ((False, False), (True, True)):
            with self.subTest(external=external, mem_matches=mem_matches):
                obs = JudgedMasterCodeObservation(
                    checkpoint=False,
                    integration_status=IntegrationState.BLOCKED,
                    closeout_status=CloseoutState.COMPLETED,
                    has_closeout_code_commit=True,
                    closeout_code_is_ancestor_of_landed=True,
                    closeout_code_strictly_past_integrated=False,
                    is_external_memory=external,
                    closeout_memory_matches_incoming=mem_matches,
                    has_integrated_code_commit=True,
                    integrated_code_is_ancestor_of_landed=True,
                )
                self.assertIs(select_judged_master_code(obs), JudgedCodeSource.INCOMING_LANDED)


class LandingPolicyTransitionAndTipClaimTests(unittest.TestCase):
    """Claim 2 (A3b/c/d/e): monotonicity, open-master refusal, and partial-landing tip containment."""

    def _assert_transition_row(self, obs: CheckpointRecordObservation) -> None:
        action = evaluate_checkpoint_record_transition(obs)
        if obs.integration_status is IntegrationState.COMPLETED:
            self.assertIs(action, CheckpointTransitionAction.ALREADY_RECORDED_COMPLETED)
            return
        if obs.checkpoint and obs.kind is not ContractKind.SERIES:
            self.assertIs(action, CheckpointTransitionAction.REFUSE_NOT_A_SERIES)
            return
        # A3d/A3e: open series with non-empty code commit and checkpoint=False MUST refuse.
        if (
            not obs.checkpoint
            and obs.kind is ContractKind.SERIES
            and obs.has_landed_code_commit
            and not obs.is_master_final_completed
        ):
            self.assertIs(action, CheckpointTransitionAction.REFUSE_MASTER_NOT_COMPLETED)
            return
        # A3e read-only empty-commit query on checkpointed remains idempotent.
        if (
            obs.integration_status is IntegrationState.CHECKPOINTED
            and not obs.checkpoint
            and not obs.has_landed_code_commit
        ):
            self.assertIs(action, CheckpointTransitionAction.ALREADY_RECORDED_CHECKPOINTED)
            return
        # A3b: non-monotonic code or external memory MUST refuse when proceeding from checkpointed.
        code_rewound = obs.has_prior_integrated_code and not obs.prior_code_is_ancestor_of_landed
        mem_rewound = (
            obs.is_external_memory
            and obs.has_prior_integrated_memory
            and obs.has_landed_memory_commit
            and not obs.prior_memory_is_ancestor_of_landed
        )
        if obs.integration_status is IntegrationState.CHECKPOINTED and obs.has_landed_code_commit:
            if obs.checkpoint and obs.same_pair:
                self.assertIs(action, CheckpointTransitionAction.ALREADY_RECORDED_CHECKPOINTED)
            elif code_rewound or mem_rewound:
                self.assertIs(action, CheckpointTransitionAction.REFUSE_NON_MONOTONIC)
            else:
                self.assertIs(action, CheckpointTransitionAction.PROCEED)

    def test_checkpoint_record_transition_exhaustive(self) -> None:
        bools = (False, True)
        for kind in ContractKind:
            for status in IntegrationState:
                for (
                    checkpoint,
                    has_code,
                    has_mem,
                    external,
                    same_pair,
                    master_final,
                    has_prior_code,
                    has_prior_mem,
                    prior_code_anc,
                    prior_mem_anc,
                ) in itertools.product(bools, repeat=10):
                    self._assert_transition_row(
                        CheckpointRecordObservation(
                            kind=kind,
                            integration_status=status,
                            checkpoint=checkpoint,
                            has_landed_code_commit=has_code,
                            has_landed_memory_commit=has_mem,
                            is_external_memory=external,
                            same_pair=same_pair,
                            is_master_final_completed=master_final,
                            has_prior_integrated_code=has_prior_code,
                            has_prior_integrated_memory=has_prior_mem,
                            prior_code_is_ancestor_of_landed=prior_code_anc,
                            prior_memory_is_ancestor_of_landed=prior_mem_anc,
                        )
                    )

    def test_tip_containment_and_master_final_predicate(self) -> None:
        with self.subTest("master_can_record_final truth table"):
            self.assertTrue(
                master_can_record_final(task_doc_readable=True, has_open_subtasks=False)
            )
            self.assertFalse(
                master_can_record_final(task_doc_readable=True, has_open_subtasks=True)
            )
            self.assertFalse(
                master_can_record_final(task_doc_readable=False, has_open_subtasks=False)
            )
            self.assertFalse(
                master_can_record_final(task_doc_readable=False, has_open_subtasks=True)
            )

        with self.subTest("select_partial_landing_tip"):
            self.assertIs(
                select_partial_landing_tip(work_tip_is_ancestor_of_landed=True),
                TipContainmentSource.WORK_BRANCH_TIP,
            )
            self.assertIs(
                select_partial_landing_tip(work_tip_is_ancestor_of_landed=False),
                TipContainmentSource.LANDED_COMMIT,
            )

        with self.subTest("partial_landing_row_acknowledges_tips exhaustive"):
            for values in itertools.product((False, True), repeat=7):
                obs = PartialLandingRowObservation(*values)
                ack = partial_landing_row_acknowledges_tips(obs)
                if not obs.code_tip_matches_row_commit and not obs.row_code_tip_contained_in_commit:
                    self.assertFalse(ack)
                if (
                    obs.is_external_memory
                    and not (obs.code_tip_matches_row_commit and obs.memory_tip_matches_row_commit)
                    and not obs.row_memory_tip_contained_in_commit
                ):
                    self.assertFalse(ack)


class LandingPolicyAbandonGuidanceDebtClaimTests(unittest.TestCase):
    """Claims 3 & 4 (A2/A4/A5): abandon guard, post-checkpoint guidance, and debt clearing."""

    def test_abandon_guard_unconditional_on_landed_work(self) -> None:
        for kind, status, force, completed_doc in itertools.product(
            ContractKind, IntegrationState, (False, True), (False, True)
        ):
            action = evaluate_abandon_guard(
                AbandonGuardObservation(
                    kind=kind,
                    integration_status=status,
                    force=force,
                    task_status_is_completed=completed_doc,
                )
            )
            if kind is ContractKind.SERIES and status in (
                IntegrationState.COMPLETED,
                IntegrationState.CHECKPOINTED,
            ):
                self.assertIs(action, AbandonGuardAction.REFUSE_SERIES_LANDED)
            elif kind is ContractKind.LEAF and status is IntegrationState.COMPLETED:
                self.assertIs(action, AbandonGuardAction.REFUSE_LEAF_LANDED)
            else:
                self.assertIs(action, AbandonGuardAction.ALLOW)
            self.assertIs(abandon_guard_action_for(kind.value, status.value), action)

    def test_guidance_carryover_and_debt_clearing(self) -> None:
        with self.subTest("checkpoint guidance and carryover commit source"):
            for status, closeout, has_code, advances in itertools.product(
                IntegrationState, CloseoutState, (False, True), (False, True)
            ):
                obs = CheckpointGuidanceObservation(
                    integration_status=status,
                    closeout_status=closeout,
                    has_closeout_code_commit=has_code,
                    closeout_advances_past_integrated=advances,
                )
                route = evaluate_checkpoint_guidance(obs)
                source = select_carryover_commit_source(obs)
                expected_pending = (
                    status is IntegrationState.CHECKPOINTED
                    and closeout is CloseoutState.COMPLETED
                    and has_code
                    and advances
                )
                self.assertEqual(
                    route is GuidanceCheckpointRoute.INTEGRATION_PENDING, expected_pending
                )
                self.assertEqual(source is CarryoverCommitSource.CLOSEOUT_PAIR, expected_pending)

        with self.subTest("stale entries clearing and sidecar matching"):
            self.assertIs(
                evaluate_stale_entries_action(has_stale_entries=False), StaleEntriesAction.CLEAR
            )
            self.assertIs(
                evaluate_stale_entries_action(has_stale_entries=True), StaleEntriesAction.RECORD
            )
            for status, has_int, code_ok, mem_ok in itertools.product(
                IntegrationState, (False, True), (False, True), (False, True)
            ):
                matched = sidecar_matches_contract_landing(
                    DebtSidecarMatchObservation(
                        integration_status=status,
                        has_integrated_code_commit=has_int,
                        code_commit_matches=code_ok,
                        memory_commit_matches=mem_ok,
                    )
                )
                if not has_int or status is not IntegrationState.COMPLETED:
                    self.assertFalse(matched)
                else:
                    self.assertEqual(matched, code_ok and mem_ok)
                fallback = retirement_allows_contract_stale_entries_fallback(
                    integration_status=status,
                    has_integrated_code_commit=has_int,
                    has_contract_stale_entries=True,
                )
                self.assertEqual(fallback, status is IntegrationState.COMPLETED and has_int)

        with self.subTest("string coercion helpers"):
            self.assertIs(contract_kind_from_str("series"), ContractKind.SERIES)
            self.assertIs(contract_kind_from_str("leaf"), ContractKind.LEAF)
            self.assertIs(contract_kind_from_str("unknown"), ContractKind.OTHER)
            self.assertIs(integration_state_from_str("checkpointed"), IntegrationState.CHECKPOINTED)
            self.assertIs(integration_state_from_str("completed"), IntegrationState.COMPLETED)
            self.assertIs(integration_state_from_str("blocked"), IntegrationState.BLOCKED)
            self.assertIs(integration_state_from_str("unknown"), IntegrationState.NOT_STARTED)
            self.assertIs(closeout_state_from_str("completed"), CloseoutState.COMPLETED)
            self.assertIs(closeout_state_from_str("not-started"), CloseoutState.NOT_STARTED)


if __name__ == "__main__":
    unittest.main()
