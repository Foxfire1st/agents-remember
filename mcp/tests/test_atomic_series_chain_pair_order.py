"""The atomic landing chain orders a memory-only leaf by the pair, not by the code commit alone.

A leaf whose code leg is ``not-applicable`` lands a memory commit and records the code position it
stood on, so two leaves can share one code commit and still be two distinct landings: each memory
commit makes the pair unique. The chain therefore orders on the pair -- code ancestry where the code
position moved, memory ancestry where it did not -- and refuses two enclosures that record the same
pair and are both not empty, as one landing recorded twice (architect D47 corrected third bullet).

Before this case existed the ordering predicate returned "unordered" in *both* directions as soon as
two leaves shared a code commit, so no total order could be built and the master closeout refused
``atomic-series-leaf-chain-invalid``: a complete atomic master containing a memory-only leaf could
not be landed by any governed route. Found by this master's own promotion attempt (register row
``D52``); the twenty-four real contracts that exposed it are named in the leaf report.

The same leaf family has a second, surviving refusal (register row ``D-45``), pinned by the class
below: the spine's admissible positions were read from the series contract alone, so a base advanced
by a *leaf-level* sync was invisible and a step to it was refused even though the leaf's own contract
records that position as synced. The new case is paid for inside this module: the identical-pair case
now also carries the second fixture pair the module used to assert separately -- the property is over
the pair, not over either commit's value -- so the module's case count is unchanged by the addition.
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

MCP_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(MCP_SRC))

from agents_remember.worktrees.queue.closeout_queue import CloseoutQueueError
from agents_remember.worktrees.series_closeout import (
    _leaf_landing_precedes,
    _require_exact_atomic_landing_chain,
    landed_chain_refusal,
)
from agents_remember.worktrees.series_merge_admission import (
    _resolve_official_cutoff_ref,
    _verified_checkpoint_base_cutoff,
)
from agents_remember.worktrees.task_resolver import leaf_enclosure_path
from agents_remember.worktrees.worktree_contract import WorktreeContract


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _init_repo(path: Path, branch: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", branch)
    _git(path, "config", "user.email", "chain@example.invalid")
    _git(path, "config", "user.name", "chain")


def _commit(repo: Path, name: str, body: str) -> str:
    (repo / name).write_text(body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", body)
    return _git(repo, "rev-parse", "HEAD")


def _branch(repo: Path, name: str, commit: str) -> None:
    """Point a ref the checked-out branch does not own, so the series tip can be placed exactly."""

    _git(repo, "branch", "-f", name, commit)


@dataclass(frozen=True)
class _Side:
    """One side of a leaf's recorded pair: the base it started from and the commit it landed."""

    base: str
    landed: str


class AtomicSeriesChainPairOrderTests(unittest.TestCase):
    """One code commit, two memory commits: two landings, ordered by memory ancestry."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.code = self.root / "code"
        self.memory = self.root / "memory"
        _init_repo(self.code, "line")
        _init_repo(self.memory, "line")
        self.code_base = _commit(self.code, "a.txt", "code base")
        self.code_next = _commit(self.code, "b.txt", "code next")
        self.memory_first = _commit(self.memory, "m1.txt", "memory first")
        self.memory_second = _commit(self.memory, "m2.txt", "memory second")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _contract(
        self,
        *,
        code: str,
        memory: str,
        leaf_id: str,
    ) -> WorktreeContract:
        return WorktreeContract(
            task_id="260915_TEST",
            task_name="chain-pair-order",
            repo_name="agents-remember",
            workflow_kind="light-task",
            memory_mode="external",
            coordination_root=self.root,
            task_root=self.root / "tasks",
            contract_path=self.root / "tasks" / f"{leaf_id}-contract.md",
            task_artifact=self.root / "tasks" / "task.md",
            worktree_group=self.root / "worktrees",
            code_repo_path=self.code,
            code_source_branch="line",
            code_work_branch=f"ar/{leaf_id}",
            code_base_commit=code,
            code_worktree=self.root / "worktrees" / leaf_id,
            memory_repo_path=self.memory,
            memory_source_branch="line",
            memory_work_branch=f"ar/{leaf_id}",
            memory_base_commit=memory,
            memory_worktree=self.root / "worktrees" / f"{leaf_id}-memory",
            integrated_code_commit=code,
            integrated_memory_content_commit=memory,
            leaf_id=leaf_id,
        )

    def test_a_shared_code_commit_with_ordered_memory_is_a_chain_step(self) -> None:
        """The memory-only leaf that landed second follows the leaf that landed first."""

        series = self._contract(code=self.code_next, memory=self.memory_first, leaf_id="L1")
        first = self._contract(code=self.code_next, memory=self.memory_first, leaf_id="L1")
        second = self._contract(code=self.code_next, memory=self.memory_second, leaf_id="L2")

        self.assertTrue(_leaf_landing_precedes(series, first, second))
        self.assertFalse(_leaf_landing_precedes(series, second, first))

    def test_code_ancestry_still_orders_when_the_code_position_moved(self) -> None:
        series = self._contract(code=self.code_base, memory=self.memory_first, leaf_id="L1")
        earlier = self._contract(code=self.code_base, memory=self.memory_first, leaf_id="L1")
        later = self._contract(code=self.code_next, memory=self.memory_second, leaf_id="L2")

        self.assertTrue(_leaf_landing_precedes(series, earlier, later))
        self.assertFalse(_leaf_landing_precedes(series, later, earlier))

    def test_an_identical_pair_is_still_one_landing_recorded_twice(self) -> None:
        """Equality on both sides stays unordered in both directions -- nothing is relaxed here.

        The property is over the pair, not over either commit's value, so both fixture pairs are
        asserted in this one case: the shared code commit with the second memory commit and with
        the first.
        """

        for memory in (self.memory_second, self.memory_first):
            series = self._contract(code=self.code_next, memory=memory, leaf_id="L1")
            one = self._contract(code=self.code_next, memory=memory, leaf_id="L1")
            two = self._contract(code=self.code_next, memory=memory, leaf_id="L2")

            self.assertFalse(_leaf_landing_precedes(series, one, two))
            self.assertFalse(_leaf_landing_precedes(series, two, one))


class AtomicSeriesLeafSyncPositionTests(unittest.TestCase):
    """A leaf-level sync position is admissible; a position no contract recorded is not.

    A sync is journaled on the contract it ran for. When a leaf's own base was advanced -- the
    memory-only leaf whose base moved to its own landing, which is row ``D-45``'s case -- the entry
    is on the *leaf's* contract, and the series contract holds only its own syncs. Reading the
    series contract alone therefore refused a step to a base the leaf's own contract records as
    synced, and named a commit that is that leaf's recorded base *and* its landing.

    Both directions are pinned here, in one case, because they are one property -- the admissible
    positions are exactly what the chain's own contracts recorded. The recorded ``codeBaseTo`` and
    ``memoryBaseTo`` admit their steps; a commit that no contract's sync ever recorded is still
    refused as history beyond the leaf landing chain.
    """

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.code = self.root / "code"
        self.memory = self.root / "memory"
        _init_repo(self.code, "line")
        _init_repo(self.memory, "line")
        self.code_first = _commit(self.code, "a.txt", "code first")
        self.code_second = _commit(self.code, "b.txt", "code second")
        self.code_synced = _commit(self.code, "c.txt", "code synced")
        self.code_foreign = _commit(self.code, "d.txt", "code foreign")
        self.memory_base = _commit(self.memory, "m0.txt", "memory base")
        self.memory_first = _commit(self.memory, "m1.txt", "memory first")
        self.memory_synced = _commit(self.memory, "m2.txt", "memory synced")
        self.memory_second = _commit(self.memory, "m3.txt", "memory second")
        self.memory_third = _commit(self.memory, "m4.txt", "memory third")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _series(self) -> WorktreeContract:
        return WorktreeContract(
            task_id="260915_TEST",
            task_name="chain-leaf-sync",
            repo_name="agents-remember",
            workflow_kind="light-task",
            memory_mode="external",
            coordination_root=self.root,
            task_root=self.root / "tasks",
            contract_path=self.root / "tasks" / "series-contract.md",
            task_artifact=self.root / "tasks" / "task.md",
            worktree_group=self.root / "worktrees",
            code_repo_path=self.code,
            code_source_branch="line",
            code_work_branch="series",
            code_base_commit=self.code_first,
            code_worktree=self.root / "worktrees" / "series",
            memory_repo_path=self.memory,
            memory_source_branch="line",
            memory_work_branch="series",
            memory_base_commit=self.memory_base,
            memory_worktree=self.root / "worktrees" / "series-memory",
            kind="series",
        )

    def _leaf(
        self,
        series: WorktreeContract,
        leaf_id: str,
        *,
        code: _Side,
        memory: _Side,
        sync_log: tuple[dict[str, str], ...] = (),
    ) -> WorktreeContract:
        return WorktreeContract(
            task_id=series.task_id,
            task_name=series.task_name,
            repo_name=series.repo_name,
            workflow_kind=series.workflow_kind,
            memory_mode=series.memory_mode,
            coordination_root=series.coordination_root,
            task_root=series.task_root,
            contract_path=leaf_enclosure_path(series.task_root, leaf_id),
            task_artifact=series.task_artifact,
            worktree_group=series.worktree_group,
            code_repo_path=self.code,
            code_source_branch=series.code_work_branch,
            code_work_branch=f"ar/{leaf_id.lower()}",
            code_base_commit=code.base,
            code_worktree=self.root / "worktrees" / leaf_id,
            memory_repo_path=self.memory,
            memory_source_branch=series.memory_work_branch,
            memory_work_branch=f"ar/{leaf_id.lower()}",
            memory_base_commit=memory.base,
            memory_worktree=self.root / "worktrees" / f"{leaf_id}-memory",
            code_commit=code.landed,
            memory_content_commit=memory.landed,
            integration_status="completed",
            integrated_code_commit=code.landed,
            integrated_memory_content_commit=memory.landed,
            kind="leaf",
            leaf_id=leaf_id,
            parent_task_name=series.task_name,
            parent_contract_path=series.contract_path,
            sync_log=sync_log,
        )

    def test_a_leaf_level_sync_position_is_admitted_and_a_silent_one_is_refused(self) -> None:
        """The union is the chain's own records: the synced base is admitted, the silent one is not.

        Three directions of one property are pinned here. The recorded position admits its step; a
        commit no contract recorded is refused; and -- the shape the 260915-KS master itself is in --
        a step whose endpoint is the MERGE of the previous landing with a recorded position admits
        that position's whole line, because that line IS what the step added. Admitting the position
        while refusing the line it introduced refused exactly what the rule names (``D-60``).
        """

        series = self._series()
        first = self._leaf(
            series,
            "L1",
            code=_Side(self.code_first, self.code_second),
            memory=_Side(self.memory_base, self.memory_first),
        )
        synced = self._leaf(
            series,
            "L2",
            code=_Side(self.code_synced, self.code_synced),
            memory=_Side(self.memory_synced, self.memory_second),
            sync_log=({"codeBaseTo": self.code_synced, "memoryBaseTo": self.memory_synced},),
        )
        _branch(self.code, "series", self.code_synced)
        _branch(self.memory, "series", self.memory_second)

        ordered = _require_exact_atomic_landing_chain(series, {"L1": first, "L2": synced})

        self.assertEqual([leaf.leaf_id for leaf in ordered], ["L1", "L2"])

        unrecorded = self._leaf(
            series,
            "L3",
            code=_Side(self.code_foreign, self.code_foreign),
            memory=_Side(self.memory_second, self.memory_third),
        )
        _branch(self.code, "series", self.code_foreign)
        _branch(self.memory, "series", self.memory_third)

        with self.assertRaises(CloseoutQueueError) as refused:
            _require_exact_atomic_landing_chain(
                series, {"L1": first, "L2": synced, "L3": unrecorded}
            )

        self.assertEqual(refused.exception.status, "atomic-series-leaf-chain-invalid")
        self.assertIn(self.code_foreign, str(refused.exception))

        # Now the third direction: a step whose ENDPOINT is the merge of the previous landing with a
        # recorded official position. Its commits are that position's own line, none of which is
        # itself a recorded position -- so a validator that admits only the positions refuses the
        # whole line, which is the 260915-KS master's real history at its L5 -> L6 step.
        line_a = _commit(self.code, "e.txt", "line a")
        line_b = _commit(self.code, "f.txt", "line b")
        self.assertNotIn(line_a, (self.code_first, self.code_synced))
        _branch(self.code, "series", self.code_second)
        _git(self.code, "checkout", "-q", "series")
        _git(self.code, "merge", "--no-ff", "--no-edit", "-m", "Merge the reconciled line", line_b)
        merged = _git(self.code, "rev-parse", "HEAD")
        reconciled = self._leaf(
            series,
            "L2",
            code=_Side(merged, merged),
            memory=_Side(self.memory_synced, self.memory_second),
            sync_log=({"codeBaseTo": merged, "memoryBaseTo": self.memory_synced},),
        )
        # `series` is the checked-out branch here, so the merge itself is what stands it on the
        # merged commit; only the memory side is a ref this worktree does not own.
        _branch(self.memory, "series", self.memory_second)

        reconciled_ordered = _require_exact_atomic_landing_chain(
            series, {"L1": first, "L2": reconciled}
        )

        self.assertEqual([leaf.leaf_id for leaf in reconciled_ordered], ["L1", "L2"])
        self.assertEqual(
            _git(self.code, "rev-list", "--no-merges", "--count", f"{self.code_second}..{merged}"),
            "4",
            "the step must carry the merged line's own commits for this direction to mean anything",
        )
        with self.subTest("checkpoint_reopened_l10_l11_l94_and_off_upstream_b"):
            self._assert_checkpoint_reopened_and_off_upstream()
        with self.subTest("checkpoint_tracking_config_and_git_errors"):
            self._assert_checkpoint_tracking_config_matrix()
        with self.subTest("checkpoint_l26_straddling_and_l38_asymmetric_boundary"):
            self._assert_checkpoint_l26_and_l38_shapes()

    def test_an_empty_landing_at_the_origin_stands_outside_the_ordering(self) -> None:
        """MIK-R61 rule 1, conforming: a leaf that changed nothing stands on the chain.

        The empty landing (recorded pair equal to its own base) at the chain's origin is
        out of the ordering but stands: the closeout orders only the leaf that landed,
        and names the empty leaf through the preview instead of refusing it.
        """

        series = self._series()
        first = self._leaf(
            series,
            "L1",
            code=_Side(self.code_first, self.code_second),
            memory=_Side(self.memory_base, self.memory_first),
        )
        empty = self._leaf(
            series,
            "L2",
            code=_Side(self.code_first, self.code_first),
            memory=_Side(self.memory_base, self.memory_base),
        )
        _branch(self.code, "series", self.code_second)
        _branch(self.memory, "series", self.memory_first)

        ordered = _require_exact_atomic_landing_chain(series, {"L1": first, "L2": empty})

        self.assertEqual([leaf.leaf_id for leaf in ordered], ["L1"])

    def test_an_empty_landing_after_a_landed_pair_stands_outside_the_ordering(self) -> None:
        """MIK-R61 rule 1, conforming: an empty landing on a landed pair stands.

        The empty leaf's pair equals the ordered leaf's landing pair: it landed
        nothing, so nothing is recorded twice. The closeout orders only the leaf
        that landed and names the empty leaf through the preview instead of
        refusing it.
        """

        series = self._series()
        first = self._leaf(
            series,
            "L1",
            code=_Side(self.code_first, self.code_second),
            memory=_Side(self.memory_base, self.memory_first),
        )
        empty = self._leaf(
            series,
            "L2",
            code=_Side(self.code_second, self.code_second),
            memory=_Side(self.memory_first, self.memory_first),
        )
        _branch(self.code, "series", self.code_second)
        _branch(self.memory, "series", self.memory_first)

        ordered = _require_exact_atomic_landing_chain(series, {"L1": first, "L2": empty})

        self.assertEqual([leaf.leaf_id for leaf in ordered], ["L1"])

    def test_a_pair_recorded_twice_by_two_nonempty_landings_is_refused(self) -> None:
        """MIK-R61 rule 1, boundary: two enclosures, same pair, both not empty.

        Architect D47 corrected third bullet: two enclosures that record the same
        pair and are both not empty refuse, as one landing recorded twice. The
        closeout names both leaves and the shared pair.
        """

        series = self._series()
        first = self._leaf(
            series,
            "L1",
            code=_Side(self.code_first, self.code_second),
            memory=_Side(self.memory_base, self.memory_first),
        )
        twice = self._leaf(
            series,
            "L2",
            code=_Side(self.code_first, self.code_second),
            memory=_Side(self.memory_base, self.memory_first),
        )
        _branch(self.code, "series", self.code_second)
        _branch(self.memory, "series", self.memory_first)

        with self.assertRaises(CloseoutQueueError) as refused:
            _require_exact_atomic_landing_chain(series, {"L1": first, "L2": twice})

        self.assertEqual(refused.exception.status, "atomic-series-leaf-chain-invalid")
        message = str(refused.exception)
        self.assertIn("'L1'", message)
        self.assertIn("'L2'", message)
        self.assertIn("one pair recorded by two enclosures", message)
        with self.subTest("checkpoint_duplicate_incomparable_and_pending_empty"):
            self._assert_checkpoint_prefix_order_and_empty_pairs()

    def test_an_empty_landing_off_the_chain_is_refused_naming_the_leaf(self) -> None:
        """MIK-R61 rule 1, boundary: an empty landing whose pair is not on the line refuses.

        The closeout names the leaf and the pair it lands nothing at.
        """

        series = self._series()
        first = self._leaf(
            series,
            "L1",
            code=_Side(self.code_first, self.code_second),
            memory=_Side(self.memory_base, self.memory_first),
        )
        foreign = self._leaf(
            series,
            "L2",
            code=_Side(self.code_foreign, self.code_foreign),
            memory=_Side(self.memory_second, self.memory_second),
        )
        _branch(self.code, "series", self.code_second)
        _branch(self.memory, "series", self.memory_first)

        with self.assertRaises(CloseoutQueueError) as refused:
            _require_exact_atomic_landing_chain(series, {"L1": first, "L2": foreign})

        self.assertEqual(refused.exception.status, "atomic-series-leaf-chain-invalid")
        message = str(refused.exception)
        self.assertIn("'L2'", message)
        self.assertIn("lands nothing", message)

    def test_a_position_that_descends_from_a_step_does_not_vacate_it(self) -> None:
        """A recorded position reaching PAST a step cannot erase the foreign commit inside it.

        The rail used to subtract every recorded position from the revision walk
        (``rev-list <later> --not <earlier> <positions>``). Subtraction removes everything a
        position reaches, so one position descending from the step's own endpoint removed the whole
        step and the check passed vacuously: a genuinely foreign commit between the previous
        landing and the next leaf's base was admitted. The repair tests MEMBERSHIP instead, and
        this case pins the four ways the vacating entry can be supplied -- recorded by the leaf
        whose own step is checked, and recorded by a different ordered leaf -- on both spines.

        Both directions of the property are one assertion: the vacated step is refused AND names
        the commit that is neither the step's endpoint nor a recorded position.

        MIK-R61 rule 1 moves three of the four vacating leaves below out of the ordering:
        each records a pair equal to its own base (an empty landing) at a position off the
        chain, so the closeout refuses the empty landing itself -- naming the leaf and its
        pair -- instead of reaching the membership proof. The verdict and the status are
        unchanged; only the diagnostic for those shapes moved. The fourth shape (code spine,
        own leaf) changed its other spine, so it is still ordered and keeps the old naming.
        """

        code_out = _commit(self.code, "e.txt", "code out")
        memory_foreign = _commit(self.memory, "m5.txt", "memory foreign")
        memory_out = _commit(self.memory, "m6.txt", "memory out")

        for spine, recorder in (
            ("code", "own"),
            ("memory", "own"),
            ("code", "other"),
            ("memory", "other"),
        ):
            with self.subTest(spine=spine, recorder=recorder):
                self._assert_the_vacating_position_is_refused(
                    spine=spine,
                    own_leaf=recorder == "own",
                    code_out=code_out,
                    memory_foreign=memory_foreign,
                    memory_out=memory_out,
                )
        with self.subTest("checkpoint_foreign_commits_and_forged_merges_above_b"):
            self._assert_checkpoint_foreign_and_forged_above_b()

    def _assert_the_vacating_position_is_refused(
        self,
        *,
        spine: str,
        own_leaf: bool,
        code_out: str,
        memory_foreign: str,
        memory_out: str,
    ) -> None:
        """One vacating configuration, built so the named spine is the one that must refuse."""

        series = self._series()
        vacated_code = spine == "code"
        # The vacating entry is recorded against the spine under test: that spine's leaf base is
        # advanced onto a commit it never reconciled with (``code_foreign`` / ``memory_foreign``),
        # while the position the contract records reaches PAST it. The other spine keeps D-45's
        # admitted shape, so a refusal can only come from the vacated spine.
        vacating = (
            {"codeBaseTo": code_out, "memoryBaseTo": self.memory_synced}
            if vacated_code
            else {"codeBaseTo": self.code_synced, "memoryBaseTo": memory_out}
        )
        first = self._leaf(
            series,
            "L1",
            code=_Side(self.code_first, self.code_second),
            memory=_Side(self.memory_base, self.memory_first),
        )
        second = self._leaf(
            series,
            "L2",
            code=(
                _Side(self.code_foreign, self.code_foreign)
                if vacated_code
                else _Side(self.code_synced, self.code_synced)
            ),
            memory=(
                _Side(memory_foreign, memory_foreign)
                if not vacated_code
                else _Side(self.memory_synced, self.memory_second)
            ),
            sync_log=(vacating,) if own_leaf else (),
        )
        contracts = {"L1": first, "L2": second}
        if own_leaf:
            # The series ref sits exactly on the last landing, so no step follows the one under test.
            _branch(self.code, "series", second.integrated_code_commit or "")
            _branch(self.memory, "series", second.integrated_memory_content_commit or "")
        else:
            # A different ordered leaf records the position, so the union is global rather than
            # per-step -- the shape L27 introduced and the shape this repair must not admit.
            third = self._leaf(
                series,
                "L3",
                code=(
                    _Side(code_out, code_out)
                    if vacated_code
                    else _Side(self.code_synced, self.code_synced)
                ),
                memory=(
                    _Side(memory_out, memory_out)
                    if not vacated_code
                    else _Side(self.memory_second, self.memory_second)
                ),
                sync_log=(vacating,),
            )
            contracts["L3"] = third
            _branch(self.code, "series", code_out if vacated_code else self.code_synced)
            _branch(self.memory, "series", memory_out if not vacated_code else self.memory_second)

        with self.assertRaises(CloseoutQueueError) as refused:
            _require_exact_atomic_landing_chain(series, contracts)

        self.assertEqual(refused.exception.status, "atomic-series-leaf-chain-invalid")
        if vacated_code and own_leaf:
            # The vacating leaf changed its other spine, so it is ordered and the
            # membership proof refuses naming the foreign commit, as before.
            named = code_out
            self.assertIn(self.code_foreign, str(refused.exception))
            self.assertNotIn(named, str(refused.exception))
            return
        # Every other shape below records a pair equal to its own base (an empty
        # landing, MIK-R61 rule 1) at a position off the chain: the closeout refuses
        # the empty landing itself -- naming the leaf and the pair it lands nothing
        # at -- instead of reaching the membership proof.
        message = str(refused.exception)
        self.assertIn("lands nothing", message)
        self.assertTrue("'L2'" in message or "'L3'" in message, message)

    def _make_cutoff_fixture(
        self, root: Path, *, with_origin: bool = True
    ) -> tuple[WorktreeContract, dict[str, WorktreeContract], dict[str, str]]:
        """Build paired repos with a reopened historical leaf below cutoff B and a new pending leaf above B."""

        code, mem = root / "code", root / "mem"
        _init_repo(code, "main")
        _init_repo(mem, "main")
        c_m0, m_m0 = _commit(code, "m0.txt", "m0"), _commit(mem, "m0.txt", "m0")
        c_l9, m_l9 = _commit(code, "l9.txt", "l9"), _commit(mem, "l9.txt", "l9")
        c_l10_v1, m_l10_v1 = _commit(code, "l10a.txt", "l10 v1"), _commit(mem, "l10a.txt", "l10 v1")
        c_l11, m_l11 = _commit(code, "l11.txt", "l11"), _commit(mem, "l11.txt", "l11")
        c_l10_v2, m_l10_v2 = _commit(code, "l10b.txt", "l10 v2"), _commit(mem, "l10b.txt", "l10 v2")
        c_b, m_b = c_l10_v2, m_l10_v2
        if with_origin:
            for repo, name in ((code, "code-origin.git"), (mem, "mem-origin.git")):
                bare = root / name
                _git(root, "init", "--bare", bare.as_posix())
                _git(repo, "remote", "add", "origin", bare.as_posix())
                _git(repo, "push", "-u", "origin", "main")
        _git(code, "checkout", "-b", "ar/master", c_b)
        _git(mem, "checkout", "-b", "ar/master", m_b)
        c_l94, m_l94 = _commit(code, "l94.txt", "l94"), _commit(mem, "l94.txt", "l94")
        series = replace(
            self._series(),
            coordination_root=root,
            task_root=root / "tasks",
            contract_path=root / "tasks" / "series-contract.md",
            task_artifact=root / "tasks" / "task.md",
            worktree_group=root / "worktrees",
            code_repo_path=code,
            code_source_branch="main",
            code_work_branch="ar/master",
            code_base_commit=c_b,
            code_worktree=code,
            memory_repo_path=mem,
            memory_source_branch="main",
            memory_work_branch="ar/master",
            memory_base_commit=m_b,
            memory_worktree=mem,
            sync_log=(
                {
                    "codeBaseFrom": c_m0,
                    "codeBaseTo": c_b,
                    "memoryBaseFrom": m_m0,
                    "memoryBaseTo": m_b,
                    "codeHeadTo": c_b,
                    "memoryHeadTo": m_b,
                },
            ),
        )
        leaf = lambda lid, cs, ms: replace(  # noqa: E731
            self._leaf(series, lid, code=cs, memory=ms),
            code_repo_path=code,
            memory_repo_path=mem,
        )
        leaves = {
            "L9": leaf("L9", _Side(c_m0, c_l9), _Side(m_m0, m_l9)),
            "L11": leaf("L11", _Side(c_l10_v1, c_l11), _Side(m_l10_v1, m_l11)),
            "L10": leaf("L10", _Side(c_l11, c_l10_v2), _Side(m_l11, m_l10_v2)),
            "L94": leaf("L94", _Side(c_b, c_l94), _Side(m_b, m_l94)),
        }
        commits = {
            "c_m0": c_m0,
            "m_m0": m_m0,
            "c_l9": c_l9,
            "m_l9": m_l9,
            "c_l10_v1": c_l10_v1,
            "m_l10_v1": m_l10_v1,
            "c_l11": c_l11,
            "m_l11": m_l11,
            "c_b": c_b,
            "m_b": m_b,
            "c_l94": c_l94,
            "m_l94": m_l94,
        }
        return series, leaves, commits

    def _run_chain(
        self,
        series: WorktreeContract,
        leaves: dict[str, WorktreeContract],
        tips: tuple[str, str],
        *,
        require_all: bool = False,
        checkpoint: bool = False,
    ) -> str | None:
        with patch(
            "agents_remember.worktrees.series_closeout.exact_atomic_leaf_contracts",
            return_value=leaves,
        ):
            return landed_chain_refusal(
                series,
                code_tip=tips[0],
                memory_tip=tips[1],
                require_all=require_all,
                checkpoint=checkpoint,
            )

    def _assert_checkpoint_reopened_and_off_upstream(self) -> None:
        with TemporaryDirectory() as tmp:
            series, leaves, c = self._make_cutoff_fixture(Path(tmp), with_origin=True)
            self.assertIsNone(
                self._run_chain(series, leaves, (c["c_l94"], c["m_l94"]), checkpoint=True)
            )
            for req_all in (False, True):
                refusal = self._run_chain(
                    series,
                    leaves,
                    (c["c_l94"], c["m_l94"]),
                    require_all=req_all,
                    checkpoint=False,
                )
                self.assertIsNotNone(refusal)
                self.assertIn(c["c_l10_v1"], refusal or "")

            # Off-upstream B (local commit ahead of origin/main on memory) withholds paired cutoff.
            assert series.memory_repo_path is not None
            _git(series.memory_repo_path, "checkout", "main")
            local_mem_b = _commit(series.memory_repo_path, "local_only.txt", "off upstream")
            _git(series.memory_repo_path, "checkout", "ar/master")
            _git(series.memory_repo_path, "merge", "--no-ff", "--no-edit", local_mem_b)
            merged_mem_tip = _git(series.memory_repo_path, "rev-parse", "HEAD")
            off_series = replace(series, memory_base_commit=local_mem_b)
            self.assertIsNone(
                _verified_checkpoint_base_cutoff(
                    off_series, code_tip=c["c_l94"], memory_tip=merged_mem_tip
                )
            )
            off_refusal = self._run_chain(
                off_series,
                leaves,
                (c["c_l94"], merged_mem_tip),
                checkpoint=True,
            )
            self.assertIsNotNone(off_refusal)
            self.assertIn(c["c_l10_v1"], off_refusal or "")

    def _assert_checkpoint_tracking_config_matrix(self) -> None:
        with TemporaryDirectory() as tmp:
            # Proven-no-upstream falls back to local source_branch and passes.
            series_no_up, leaves_no_up, c0 = self._make_cutoff_fixture(
                Path(tmp) / "no_up", with_origin=False
            )
            self.assertIsNone(
                self._run_chain(
                    series_no_up,
                    leaves_no_up,
                    (c0["c_l94"], c0["m_l94"]),
                    checkpoint=True,
                )
            )

            # Broken tracking config (remote only, empty remote, or local "." tracking) withholds cutoff.
            series_brk, leaves_brk, c1 = self._make_cutoff_fixture(
                Path(tmp) / "broken", with_origin=False
            )
            _git(series_brk.code_repo_path, "config", "branch.main.remote", "origin")
            ref_half = self._run_chain(
                series_brk,
                leaves_brk,
                (c1["c_l94"], c1["m_l94"]),
                checkpoint=True,
            )
            self.assertIn(c1["c_l10_v1"], ref_half or "")
            _git(series_brk.code_repo_path, "config", "branch.main.remote", "")
            _git(series_brk.code_repo_path, "config", "branch.main.merge", "refs/heads/main")
            ref_empty = self._run_chain(
                series_brk,
                leaves_brk,
                (c1["c_l94"], c1["m_l94"]),
                checkpoint=True,
            )
            self.assertIn(c1["c_l10_v1"], ref_empty or "")
            # Local-branch tracking (remote = ".") is never a remote-tracking upstream ref (L97-R2).
            _git(series_brk.code_repo_path, "config", "branch.main.remote", ".")
            self.assertIsNone(
                _resolve_official_cutoff_ref(series_brk.code_repo_path, "main", side="code")
            )
            self.assertIsNone(
                _resolve_official_cutoff_ref(
                    series_brk.code_repo_path, " refs/heads/main", side="code"
                )
            )
            ref_local_track = self._run_chain(
                series_brk,
                leaves_brk,
                (c1["c_l94"], c1["m_l94"]),
                checkpoint=True,
            )
            self.assertIn(c1["c_l10_v1"], ref_local_track or "")

            # Missing tracking ref (config present, refs/remotes/origin/main deleted) withholds cutoff.
            series_miss, leaves_miss, c2 = self._make_cutoff_fixture(
                Path(tmp) / "missing_ref", with_origin=True
            )
            _git(series_miss.code_repo_path, "update-ref", "-d", "refs/remotes/origin/main")
            ref_miss = self._run_chain(
                series_miss,
                leaves_miss,
                (c2["c_l94"], c2["m_l94"]),
                checkpoint=True,
            )
            self.assertIn(c2["c_l10_v1"], ref_miss or "")

            # Unreadable Git error (corrupt config or unreadable B) surfaces directly.
            bad_b_series = replace(series_no_up, code_base_commit="0" * 40)
            ref_bad_b = self._run_chain(
                bad_b_series,
                {"L94": leaves_no_up["L94"]},
                (c0["c_l94"], c0["m_l94"]),
                checkpoint=True,
            )
            self.assertIn("cannot be read", ref_bad_b or "")
            (series_miss.code_repo_path / ".git" / "config").write_text(
                "[broken\n", encoding="utf-8"
            )
            ref_corrupt = self._run_chain(
                series_miss,
                leaves_miss,
                (c2["c_l94"], c2["m_l94"]),
                checkpoint=True,
            )
            self.assertIn("cannot read", ref_corrupt or "")

    def _assert_checkpoint_l26_and_l38_shapes(self) -> None:
        with TemporaryDirectory() as tmp:
            # Straddling merge shape: pending leaf started before B and merged B afterwards on both sides.
            s26, leaves26, c = self._make_cutoff_fixture(Path(tmp) / "l26", with_origin=True)
            assert s26.memory_repo_path is not None
            code, mem = s26.code_repo_path, s26.memory_repo_path
            _git(code, "checkout", "main")
            _git(mem, "checkout", "main")
            c_b2 = _commit(code, "up_c.txt", "upstream code B2")
            m_b2 = _commit(mem, "up_m.txt", "upstream mem B2")
            _git(code, "push", "origin", "main")
            _git(mem, "push", "origin", "main")
            _git(code, "checkout", "-B", "ar/master", c["c_l94"])
            _git(mem, "checkout", "-B", "ar/master", c["m_l94"])
            _git(code, "merge", "--no-ff", "--no-edit", "-m", "sync B2 code", c_b2)
            _git(mem, "merge", "--no-ff", "--no-edit", "-m", "sync B2 mem", m_b2)
            c_mrg = _git(code, "rev-parse", "HEAD")
            m_mrg = _git(mem, "rev-parse", "HEAD")
            s26_synced = replace(
                s26,
                code_base_commit=c_b2,
                memory_base_commit=m_b2,
                sync_log=(
                    *s26.sync_log,
                    {
                        "codeBaseFrom": c["c_b"],
                        "codeBaseTo": c_b2,
                        "memoryBaseFrom": c["m_b"],
                        "memoryBaseTo": m_b2,
                        "codeHeadTo": c_mrg,
                        "memoryHeadTo": m_mrg,
                    },
                ),
            )
            self.assertIsNone(
                self._run_chain(s26_synced, leaves26, (c_mrg, m_mrg), checkpoint=True)
            )
            self.assertIn(
                c["c_l10_v1"],
                self._run_chain(s26_synced, leaves26, (c_mrg, m_mrg), checkpoint=False) or "",
            )

            # Asymmetric per-side boundary: code leg straddles below B_code while memory leg starts
            # at/above B_mem; a foreign commit between B_mem and the pending leaf memory base must
            # still be refused by step 0.
            _git(mem, "checkout", "-B", "ar/master", m_b2)
            m_l38_ok = _commit(mem, "l38_ok.txt", "l38 mem ok")
            l38_ok = replace(
                leaves26["L94"],
                leaf_id="L38",
                contract_path=leaf_enclosure_path(s26.task_root, "L38"),
                memory_base_commit=m_b2,
                memory_content_commit=m_l38_ok,
                integrated_memory_content_commit=m_l38_ok,
            )
            leaves38 = {k: v for k, v in leaves26.items() if k != "L94"} | {"L38": l38_ok}
            self.assertIsNone(
                self._run_chain(s26_synced, leaves38, (c_mrg, m_l38_ok), checkpoint=True)
            )
            _git(mem, "checkout", "-B", "ar/master", m_b2)
            m_foreign = _commit(mem, "foreign_mem.txt", "foreign mem before L38")
            m_l38_bad = _commit(mem, "l38_bad.txt", "l38 mem after foreign")
            l38_bad = replace(
                l38_ok,
                memory_base_commit=m_foreign,
                memory_content_commit=m_l38_bad,
                integrated_memory_content_commit=m_l38_bad,
            )
            ref_l38 = self._run_chain(
                s26_synced,
                {k: v for k, v in leaves26.items() if k != "L94"} | {"L38": l38_bad},
                (c_mrg, m_l38_bad),
                checkpoint=True,
            )
            self.assertIn(m_foreign, ref_l38 or "")

    def _assert_checkpoint_prefix_order_and_empty_pairs(self) -> None:
        with TemporaryDirectory() as tmp:
            series, leaves, c = self._make_cutoff_fixture(Path(tmp), with_origin=True)
            assert series.memory_repo_path is not None
            # Duplicate nonempty pair (even historical <= B) still refuses under checkpoint=True.
            dup_leaf = replace(
                leaves["L11"],
                leaf_id="L11_DUP",
                contract_path=leaf_enclosure_path(series.task_root, "L11_DUP"),
            )
            ref_dup = self._run_chain(
                series,
                {**leaves, "L11_DUP": dup_leaf},
                (c["c_l94"], c["m_l94"]),
                checkpoint=True,
            )
            self.assertIn("one pair recorded by two enclosures", ref_dup or "")

            # Incomparable nonempty pair still refuses under checkpoint=True.
            _git(series.code_repo_path, "checkout", "-b", "side-branch", c["c_b"])
            c_side = _commit(series.code_repo_path, "side.txt", "side branch")
            _git(series.code_repo_path, "checkout", "ar/master")
            inc_leaf = replace(
                leaves["L94"],
                leaf_id="L95_SIDE",
                contract_path=leaf_enclosure_path(series.task_root, "L95_SIDE"),
                code_commit=c_side,
                integrated_code_commit=c_side,
            )
            ref_inc = self._run_chain(
                series,
                {**leaves, "L95_SIDE": inc_leaf},
                (c["c_l94"], c["m_l94"]),
                checkpoint=True,
            )
            self.assertIn("not ordered", ref_inc or "")

            # Pending-only empty landing on (B_code, B_mem) passes; off-chain/mismatched pair refuses.
            hist_only = {k: v for k, v in leaves.items() if k != "L94"}
            empty_ok = replace(
                leaves["L94"],
                leaf_id="L95_EMPTY",
                contract_path=leaf_enclosure_path(series.task_root, "L95_EMPTY"),
                code_base_commit=c["c_b"],
                code_commit=c["c_b"],
                integrated_code_commit=c["c_b"],
                memory_base_commit=c["m_b"],
                memory_content_commit=c["m_b"],
                integrated_memory_content_commit=c["m_b"],
            )
            self.assertIsNone(
                self._run_chain(
                    series,
                    {**hist_only, "L95_EMPTY": empty_ok},
                    (c["c_b"], c["m_b"]),
                    checkpoint=True,
                )
            )
            empty_mismatch = replace(
                empty_ok,
                code_base_commit=c["c_l94"],
                code_commit=c["c_l94"],
                integrated_code_commit=c["c_l94"],
            )
            ref_empty = self._run_chain(
                series,
                {**leaves, "L95_EMPTY": empty_mismatch},
                (c["c_l94"], c["m_l94"]),
                checkpoint=True,
            )
            self.assertIn("lands nothing", ref_empty or "")

    def _assert_checkpoint_foreign_and_forged_above_b(self) -> None:
        with TemporaryDirectory() as tmp:
            series, leaves, c = self._make_cutoff_fixture(Path(tmp), with_origin=True)
            code, mem = series.code_repo_path, series.memory_repo_path
            assert mem is not None
            hist_only = {k: v for k, v in leaves.items() if k != "L94"}

            # 1. 0 pending leaves: foreign non-merge commit above B refuses.
            _git(code, "checkout", "-B", "case-0", c["c_b"])
            f0 = _commit(code, "f0.txt", "foreign with zero pending")
            self.assertIn(
                f0,
                self._run_chain(series, hist_only, (f0, c["m_b"]), checkpoint=True) or "",
            )

            # 2. Before first new leaf (explicit step 0): foreign commit between B and the pending base refuses.
            c_l94_after_f0 = _commit(code, "l94_f0.txt", "l94 after f0")
            l94_step0 = replace(
                leaves["L94"],
                code_base_commit=f0,
                code_commit=c_l94_after_f0,
                integrated_code_commit=c_l94_after_f0,
            )
            self.assertIn(
                f0,
                self._run_chain(
                    series,
                    {**hist_only, "L94": l94_step0},
                    (c_l94_after_f0, c["m_l94"]),
                    checkpoint=True,
                )
                or "",
            )

            # 3. Between pending leaves & 4. At tip: foreign commit refuses in both positions.
            _git(code, "checkout", "ar/master")
            f_mid = _commit(code, "f_mid.txt", "foreign between pending leaves")
            c_l95 = _commit(code, "l95.txt", "l95")
            _git(mem, "checkout", "ar/master")
            m_l95 = _commit(mem, "l95.txt", "l95 mem")
            l95 = replace(
                leaves["L94"],
                leaf_id="L95",
                contract_path=leaf_enclosure_path(series.task_root, "L95"),
                code_base_commit=f_mid,
                code_commit=c_l95,
                integrated_code_commit=c_l95,
                memory_base_commit=c["m_l94"],
                memory_content_commit=m_l95,
                integrated_memory_content_commit=m_l95,
            )
            self.assertIn(
                f_mid,
                self._run_chain(series, {**leaves, "L95": l95}, (c_l95, m_l95), checkpoint=True)
                or "",
            )
            self.assertIn(
                f_mid,
                self._run_chain(series, leaves, (f_mid, c["m_l94"]), checkpoint=True) or "",
            )
            self._assert_checkpoint_forged_merge_above_b(series, leaves, hist_only, c)

    def _assert_checkpoint_forged_merge_above_b(
        self,
        series: WorktreeContract,
        leaves: dict[str, WorktreeContract],
        hist_only: dict[str, WorktreeContract],
        c: dict[str, str],
    ) -> None:
        code = series.code_repo_path
        # Pure forged merge above B (both parents admitted so --no-merges is empty,
        # even with a legacy pre-B sync_log entry and a later descendant leaf!).
        _git(code, "checkout", "-B", "forged-main", c["c_b"])
        forged_tree = _git(code, "rev-parse", f"{c['c_b']}^{{tree}}")
        forged_merge = _git(
            code,
            "commit-tree",
            forged_tree,
            "-p",
            c["c_b"],
            "-p",
            c["c_l9"],
            "-m",
            "forged merge above B",
        )
        _git(code, "reset", "--hard", forged_merge)
        c_after_forged = _commit(code, "after_forged.txt", "leaf after forged merge")
        legacy_series = replace(
            series,
            sync_log=(
                {
                    "codeBaseFrom": c["c_m0"],
                    "codeBaseTo": c["c_b"],
                    "memoryBaseFrom": c["m_m0"],
                    "memoryBaseTo": c["m_b"],
                },
            ),
        )
        l94_desc = replace(
            leaves["L94"],
            code_base_commit=forged_merge,
            code_commit=c_after_forged,
            integrated_code_commit=c_after_forged,
        )
        self.assertIn(
            forged_merge,
            self._run_chain(
                legacy_series,
                {**hist_only, "L94": l94_desc},
                (c_after_forged, c["m_l94"]),
                checkpoint=True,
            )
            or "",
        )
        self._assert_checkpoint_forged_payload_with_descendant_sync(series, leaves, hist_only, c)

    def _assert_checkpoint_forged_payload_with_descendant_sync(
        self,
        series: WorktreeContract,
        leaves: dict[str, WorktreeContract],
        hist_only: dict[str, WorktreeContract],
        c: dict[str, str],
    ) -> None:
        code = series.code_repo_path
        # Descendant-leaf sync position cannot vacate a forged merge carrying injected content (L97-R3).
        _git(code, "checkout", "-B", "forged-payload", c["c_b"])
        (code / "injected.txt").write_text("injected payload\n", encoding="utf-8")
        _git(code, "add", "injected.txt")
        injected_tree = _git(code, "write-tree")
        payload_merge = _git(
            code,
            "commit-tree",
            injected_tree,
            "-p",
            c["c_b"],
            "-p",
            c["c_l9"],
            "-m",
            "forged merge with injected payload",
        )
        _git(code, "reset", "--hard", payload_merge)
        c_after_payload = _commit(code, "after_payload.txt", "pending leaf after payload merge")
        c_next_leaf = _commit(code, "next_leaf.txt", "subsequent synced leaf")
        assert series.memory_repo_path is not None
        _git(series.memory_repo_path, "checkout", "-B", "mem-payload", c["m_l94"])
        m_next_leaf = _commit(series.memory_repo_path, "next_leaf.txt", "next leaf mem")
        l_first = replace(
            leaves["L94"],
            code_base_commit=payload_merge,
            code_commit=c_after_payload,
            integrated_code_commit=c_after_payload,
        )
        l_synced = replace(
            leaves["L94"],
            leaf_id="L95",
            contract_path=leaf_enclosure_path(series.task_root, "L95"),
            code_base_commit=c_after_payload,
            code_commit=c_next_leaf,
            integrated_code_commit=c_next_leaf,
            memory_base_commit=c["m_l94"],
            memory_content_commit=m_next_leaf,
            integrated_memory_content_commit=m_next_leaf,
            sync_log=(
                {
                    "codeBaseFrom": c["c_b"],
                    "codeBaseTo": c_after_payload,
                    "memoryBaseFrom": c["m_b"],
                    "memoryBaseTo": c["m_l94"],
                    "codeHeadTo": c_after_payload,
                    "memoryHeadTo": c["m_l94"],
                },
            ),
        )
        self.assertIn(
            payload_merge,
            self._run_chain(
                series,
                {**hist_only, "L94": l_first, "L95": l_synced},
                (c_next_leaf, m_next_leaf),
                checkpoint=True,
            )
            or "",
        )


if __name__ == "__main__":
    unittest.main()
