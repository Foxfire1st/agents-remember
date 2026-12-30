"""Pure policy tests for worktrees.series_chain.policy backing the five formal claims."""

from __future__ import annotations

import unittest
from dataclasses import replace

from agents_remember.worktrees.series_chain.policy import (
    AuthoritySource,
    ExpansionRefusalReason,
    HopDisposition,
    HopObservation,
    LiveLeafObservation,
    LocatorObservationKind,
    admitted_generation_items,
    classify_archived_hop,
    decide_live_leaf_entry,
    evaluate_leaf_expansion,
    partition_cutoff_prefix_indices,
    select_authority_source,
)

_CLEAN_HOP = HopObservation(
    cycle_detected=False,
    crypto_and_identity_valid=True,
    is_worktree_cleanup=True,
    integration_completed=True,
    metadata_binding_valid=True,
    commits_readable=True,
    code_on_tip=True,
    memory_on_tip=True,
    base_to_integrated_valid=True,
)

_LIVE_OBS = LiveLeafObservation(
    require_all=False,
    live_landed=True,
    live_is_reopened=False,
    locator_kind=LocatorObservationKind.ADDRESSABLE,
    has_successor_markers=False,
    live_locator_identity_valid=True,
    terminal_authority_valid=True,
    state_a_hop=None,
)


def _clean_hop(**overrides: object) -> HopObservation:
    return replace(_CLEAN_HOP, **overrides)  # type: ignore[arg-type]


def _live_obs(**overrides: object) -> LiveLeafObservation:
    return replace(_LIVE_OBS, **overrides)  # type: ignore[arg-type]


class PolicyFailClosedClaimTests(unittest.TestCase):
    """Claim 1: tamper, cycle, unreadable locator/OID, incomplete pub, and split-brain fail closed."""

    def test_tamper_and_cycle_evaluated_before_clean_hop_skip(self) -> None:
        abandoned_tampered = _clean_hop(
            crypto_and_identity_valid=False,
            is_worktree_cleanup=False,
            integration_completed=False,
            code_on_tip=False,
            memory_on_tip=False,
        )
        decision = classify_archived_hop(abandoned_tampered)
        self.assertEqual(
            (decision.disposition, decision.refusal),
            (HopDisposition.REFUSE, ExpansionRefusalReason.HOP_TAMPERED),
        )
        cyclic = _clean_hop(cycle_detected=True, is_worktree_cleanup=False)
        cycle_decision = classify_archived_hop(cyclic)
        self.assertEqual(
            (cycle_decision.disposition, cycle_decision.refusal),
            (HopDisposition.REFUSE, ExpansionRefusalReason.HOP_CYCLE),
        )

    def test_split_brain_and_unreadable_oid_refuse_with_no_prefix_emitted(self) -> None:
        bad_hops = (
            (
                _clean_hop(code_on_tip=True, memory_on_tip=False),
                ExpansionRefusalReason.SPLIT_BRAIN_ANCESTRY,
            ),
            (
                _clean_hop(code_on_tip=False, memory_on_tip=True),
                ExpansionRefusalReason.SPLIT_BRAIN_ANCESTRY,
            ),
            (_clean_hop(commits_readable=False), ExpansionRefusalReason.COMMIT_UNREADABLE),
            (
                _clean_hop(metadata_binding_valid=False),
                ExpansionRefusalReason.CLEANUP_CONTRACT_MALFORMED,
            ),
            (
                _clean_hop(base_to_integrated_valid=False),
                ExpansionRefusalReason.CLEANUP_CONTRACT_MALFORMED,
            ),
            (_clean_hop(crypto_and_identity_valid=False), ExpansionRefusalReason.HOP_TAMPERED),
            (_clean_hop(cycle_detected=True), ExpansionRefusalReason.HOP_CYCLE),
        )
        live = _live_obs(live_landed=True, locator_kind=LocatorObservationKind.ADDRESSABLE)
        for bad_hop, expected_reason in bad_hops:
            with self.subTest(reason=expected_reason):
                res = evaluate_leaf_expansion(live, [_clean_hop(), bad_hop, _clean_hop()])
                self.assertEqual(res.refusal, expected_reason)
                self.assertFalse(res.admit_live)
                self.assertFalse(res.admit_state_a)
                self.assertEqual(res.admitted_hop_indices, ())

    def test_invalid_live_locator_states_refuse_atomically(self) -> None:
        cases = (
            (
                _live_obs(locator_kind=LocatorObservationKind.UNREADABLE),
                ExpansionRefusalReason.LOCATOR_UNREADABLE,
            ),
            (
                _live_obs(locator_kind=LocatorObservationKind.RESERVED),
                ExpansionRefusalReason.INCOMPLETE_PUBLICATION,
            ),
            (
                _live_obs(locator_kind=LocatorObservationKind.MANIFEST_PROVEN),
                ExpansionRefusalReason.INCOMPLETE_PUBLICATION,
            ),
            (
                _live_obs(
                    locator_kind=LocatorObservationKind.ADDRESSABLE,
                    live_locator_identity_valid=False,
                ),
                ExpansionRefusalReason.LOCATOR_IDENTITY_MISMATCH,
            ),
            (
                _live_obs(
                    locator_kind=LocatorObservationKind.ADDRESSABLE,
                    live_is_reopened=True,
                ),
                ExpansionRefusalReason.LOCATOR_IDENTITY_MISMATCH,
            ),
            (
                _live_obs(
                    locator_kind=LocatorObservationKind.MISSING,
                    live_is_reopened=True,
                    live_landed=False,
                ),
                ExpansionRefusalReason.LOCATOR_MISSING_ON_REOPEN,
            ),
            (
                _live_obs(
                    locator_kind=LocatorObservationKind.MISSING,
                    has_successor_markers=True,
                ),
                ExpansionRefusalReason.LOCATOR_MISSING_WITH_SUCCESSOR_MARKER,
            ),
            (
                _live_obs(
                    locator_kind=LocatorObservationKind.TERMINAL_ARCHIVED,
                    terminal_authority_valid=False,
                ),
                ExpansionRefusalReason.TERMINAL_AUTHORITY_INVALID,
            ),
        )
        for live, expected in cases:
            with self.subTest(expected=expected):
                res = evaluate_leaf_expansion(live, [_clean_hop()])
                self.assertEqual(res.refusal, expected)
                self.assertFalse(res.admit_live)
                self.assertFalse(res.admit_state_a)
                self.assertEqual(res.admitted_hop_indices, ())


class PolicyLiveGateAndStateAClaimTests(unittest.TestCase):
    """Claim 2: strict require_all live gate and State A (reopen-reset) admission."""

    def test_require_all_refuses_when_live_not_landed_regardless_of_valid_predecessors(
        self,
    ) -> None:
        for kind in LocatorObservationKind:
            with self.subTest(kind=kind):
                live = _live_obs(
                    require_all=True,
                    live_landed=False,
                    live_is_reopened=(kind is LocatorObservationKind.TERMINAL_ARCHIVED),
                    locator_kind=kind,
                    state_a_hop=_clean_hop(),
                )
                res = evaluate_leaf_expansion(live, [_clean_hop()])
                self.assertEqual(res.refusal, ExpansionRefusalReason.LIVE_NOT_LANDED)
                self.assertEqual(res.admitted_hop_indices, ())

    def test_state_a_reopen_reset_admits_eligible_hop_and_walks_predecessors(self) -> None:
        live = _live_obs(
            require_all=False,
            live_landed=False,
            live_is_reopened=True,
            locator_kind=LocatorObservationKind.TERMINAL_ARCHIVED,
            terminal_authority_valid=True,
            state_a_hop=_clean_hop(),
        )
        res = evaluate_leaf_expansion(live, [_clean_hop()])
        self.assertIsNone(res.refusal)
        self.assertFalse(res.admit_live)
        self.assertTrue(res.admit_state_a)
        self.assertEqual(res.admitted_hop_indices, (0,))

    def test_state_a_missing_or_refused_hop_fails_closed(self) -> None:
        missing = _live_obs(
            require_all=False,
            live_landed=False,
            live_is_reopened=True,
            locator_kind=LocatorObservationKind.TERMINAL_ARCHIVED,
            state_a_hop=None,
        )
        self.assertEqual(
            decide_live_leaf_entry(missing).refusal,
            ExpansionRefusalReason.TERMINAL_AUTHORITY_INVALID,
        )
        split = _live_obs(
            require_all=False,
            live_landed=False,
            live_is_reopened=True,
            locator_kind=LocatorObservationKind.TERMINAL_ARCHIVED,
            state_a_hop=_clean_hop(code_on_tip=True, memory_on_tip=False),
        )
        self.assertEqual(
            decide_live_leaf_entry(split).refusal,
            ExpansionRefusalReason.SPLIT_BRAIN_ANCESTRY,
        )


class PolicyCompletenessIsolationAndNonWideningTests(unittest.TestCase):
    """Claims 3, 4, and 5: completeness, ArchiveOnly, non-widening, and cutoff monotonicity."""

    def test_completeness_skips_abandoned_unlanded_and_off_tip_and_enforces_archive_only(
        self,
    ) -> None:
        hops = (
            _clean_hop(),
            _clean_hop(is_worktree_cleanup=False),
            _clean_hop(integration_completed=False),
            _clean_hop(code_on_tip=False, memory_on_tip=False),
            _clean_hop(),
        )
        res = evaluate_leaf_expansion(_live_obs(), hops)
        self.assertIsNone(res.refusal)
        self.assertTrue(res.admit_live)
        self.assertEqual(res.admitted_hop_indices, (0, 4))
        self.assertEqual(res.live_authority_source, AuthoritySource.LIVE_OR_ARCHIVE)
        self.assertEqual(res.archived_authority_source, AuthoritySource.ARCHIVE_ONLY)
        self.assertEqual(select_authority_source(is_live=False), AuthoritySource.ARCHIVE_ONLY)
        self.assertEqual(select_authority_source(is_live=True), AuthoritySource.LIVE_OR_ARCHIVE)

    def test_authority_non_widening_excludes_non_admitted_generations(self) -> None:
        projected = admitted_generation_items(
            ("series-head",),
            (
                (True, ("gen1-head",)),
                (False, ("abandoned-head",)),
                (False, ("off-tip-head",)),
                (True, ("live-head",)),
            ),
        )
        self.assertEqual(projected, ("series-head", "gen1-head", "live-head"))

    def test_cutoff_prefix_monotonicity_for_k_generations_and_interleaved_refusal(self) -> None:
        split = partition_cutoff_prefix_indices((True, True, True, False, False))
        self.assertIsNotNone(split)
        assert split is not None
        self.assertEqual(split.historical_indices, (0, 1, 2))
        self.assertEqual(split.pending_indices, (3, 4))
        self.assertEqual(split.historical_indices + split.pending_indices, (0, 1, 2, 3, 4))

        all_hist = partition_cutoff_prefix_indices((True, True, True))
        assert all_hist is not None
        self.assertEqual((all_hist.historical_indices, all_hist.pending_indices), ((0, 1, 2), ()))

        all_pending = partition_cutoff_prefix_indices((False, False))
        assert all_pending is not None
        self.assertEqual(
            (all_pending.historical_indices, all_pending.pending_indices), ((), (0, 1))
        )

        self.assertIsNone(partition_cutoff_prefix_indices((True, False, True)))
        self.assertIsNone(partition_cutoff_prefix_indices((False, True)))
