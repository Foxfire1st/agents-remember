"""The knowledge-index cache's working-set budget and the eviction it drives.

One master's memory trees are one working set: both sides of every leaf review, about eighteen
indexes of a hundred megabytes each. The budget is therefore stated three ways -- a total, a
guarantee and a ceiling for each active master -- and eviction is ordered by what a master still
holds. When the total exceeds the budget:

1. entries no active master holds go first (the files of retired or completed masters), least
   recently used first;
2. then the least recently used entries of the active masters above their ceiling;
3. then the least recently used entries across the active masters.

No step evicts an active master below its guarantee. When the active guarantees together exceed the
budget, or eviction reaches the guarantees before the total fits, the pass reports the shortfall
instead of breaking them silently: the developer's total is expected to cover the active set, and a
state that does not fit is a fact to surface, not to hide.

The report is read-only: it stats the cache directory and reads the small attribution sidecars, and
it never opens, builds or evicts an index.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from agents_remember.errors import IndexBudgetError
from agents_remember.memory.knowledge_index.attribution import MasterClaim

__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_PER_MASTER_CEILING_BYTES",
    "DEFAULT_PER_MASTER_GUARANTEE_BYTES",
    "RECENT_DECISION_LIMIT",
    "BudgetReport",
    "EvictionDecision",
    "EvictionPass",
    "IndexEntry",
    "MasterUsage",
    "WorkingSetBudget",
    "guarantee_shortfall",
    "plan_eviction",
    "report",
]

_GIB: Final = 1024**3
# The developer's 16 GiB total, 2 GiB guarantee and 4 GiB ceiling per active master.
DEFAULT_MAX_BYTES: Final = 16 * _GIB
DEFAULT_PER_MASTER_GUARANTEE_BYTES: Final = 2 * _GIB
DEFAULT_PER_MASTER_CEILING_BYTES: Final = 4 * _GIB
# A bounded recent list is enough to explain the last pass; the decisions themselves are not a log.
RECENT_DECISION_LIMIT: Final = 16

EvictionReason = Literal["age", "retired", "ceiling", "budget"]


@dataclass(frozen=True)
class WorkingSetBudget:
    """The cache's total, and the guarantee and ceiling one active master is evicted against.

    The three are configured together because they only mean something together: a guarantee above
    the ceiling would protect more than the fair share it is a floor for, and a ceiling above the
    total would promise a share the whole cache cannot hold.
    """

    max_bytes: int = DEFAULT_MAX_BYTES
    per_master_guarantee_bytes: int = DEFAULT_PER_MASTER_GUARANTEE_BYTES
    per_master_ceiling_bytes: int = DEFAULT_PER_MASTER_CEILING_BYTES

    def __post_init__(self) -> None:
        for name, value in (
            ("max_bytes", self.max_bytes),
            ("per_master_guarantee_bytes", self.per_master_guarantee_bytes),
            ("per_master_ceiling_bytes", self.per_master_ceiling_bytes),
        ):
            if value < 0:
                raise IndexBudgetError(
                    f"the knowledge-index budget's {name} is {value}; a size is never negative"
                )
        if self.per_master_guarantee_bytes > self.per_master_ceiling_bytes:
            raise IndexBudgetError(
                f"the knowledge-index budget guarantees each active master "
                f"{self.per_master_guarantee_bytes} bytes but caps it at "
                f"{self.per_master_ceiling_bytes}; lower the guarantee or raise the ceiling"
            )
        if self.per_master_ceiling_bytes > self.max_bytes:
            raise IndexBudgetError(
                f"the knowledge-index budget caps each active master at "
                f"{self.per_master_ceiling_bytes} bytes above its {self.max_bytes}-byte total; "
                "raise the total or lower the ceiling"
            )


@dataclass(frozen=True)
class IndexEntry:
    """One index file as the pass sees it: its bytes, its recency, and the masters it serves."""

    path: Path
    bytes: int
    last_used: float
    masters: tuple[MasterClaim, ...]


@dataclass(frozen=True)
class EvictionDecision:
    """One file one pass removed, why, and its size at removal."""

    path: str
    reason: EvictionReason
    bytes: int


@dataclass(frozen=True)
class EvictionPass:
    """What one pass removed, the bytes still over the budget, and the guarantees it could not fit."""

    removed: tuple[IndexEntry, ...]
    decisions: tuple[EvictionDecision, ...]
    over_budget_bytes: int
    shortfall_bytes: int


def plan_eviction(
    entries: Sequence[IndexEntry], budget: WorkingSetBudget, *, keep: Path | None = None
) -> EvictionPass:
    """The entries one pass removes and the budget state it leaves; ``keep`` is never removed."""

    eviction = _Eviction(entries, budget, keep)
    if eviction.over():
        eviction.retired_first()
        eviction.over_ceiling()
        eviction.across_masters()
    return EvictionPass(
        removed=tuple(eviction.removed),
        decisions=tuple(eviction.decisions),
        over_budget_bytes=max(eviction.total - budget.max_bytes, 0),
        shortfall_bytes=guarantee_shortfall(entries, budget),
    )


class _Eviction:
    """One pass's state: least-recently-used order, the running total, and active-master usage."""

    def __init__(
        self, entries: Sequence[IndexEntry], budget: WorkingSetBudget, keep: Path | None
    ) -> None:
        self.budget = budget
        self.keep = keep
        self.entries = sorted(entries, key=lambda entry: (entry.last_used, entry.path.name))
        self.total = sum(entry.bytes for entry in self.entries)
        self.usage = _active_usage(self.entries)
        self.removed: list[IndexEntry] = []
        self.decisions: list[EvictionDecision] = []
        self.taken: set[Path] = set()

    def over(self) -> bool:
        return self.total > self.budget.max_bytes

    def retired_first(self) -> None:
        """Class 1: a file no active master holds serves only retired or completed masters."""
        for entry in self._candidates():
            if not _active_claimants(entry):
                self._take(entry, "retired")

    def over_ceiling(self) -> None:
        """Class 2: the least recently used entries of a master above its ceiling."""
        ceiling = self.budget.per_master_ceiling_bytes
        for entry in self._candidates():
            claimants = _active_claimants(entry)
            if not any(self.usage[name] > ceiling for name in claimants):
                continue
            if self._removable(entry):
                self._take(entry, "ceiling")

    def across_masters(self) -> None:
        """Class 3: least recently used across active masters, never below a guarantee."""
        for entry in self._candidates():
            if _active_claimants(entry) and self._removable(entry):
                self._take(entry, "budget")

    def _candidates(self) -> Iterator[IndexEntry]:
        """Every entry the pass may still consider, least recently used first, while over budget."""
        for entry in self.entries:
            if not self.over():
                return
            if entry.path == self.keep or entry.path in self.taken:
                continue
            yield entry

    def _removable(self, entry: IndexEntry) -> bool:
        guarantee = self.budget.per_master_guarantee_bytes
        return all(self.usage[name] - entry.bytes >= guarantee for name in _active_claimants(entry))

    def _take(self, entry: IndexEntry, reason: EvictionReason) -> None:
        self.total -= entry.bytes
        for name in _active_claimants(entry):
            self.usage[name] -= entry.bytes
        self.taken.add(entry.path)
        self.removed.append(entry)
        self.decisions.append(EvictionDecision(entry.path.name, reason, entry.bytes))


def _active_claimants(entry: IndexEntry) -> tuple[str, ...]:
    return tuple(dict.fromkeys(claim.identity for claim in entry.masters if claim.active))


def _active_usage(entries: Iterable[IndexEntry]) -> dict[str, int]:
    usage: dict[str, int] = {}
    for entry in entries:
        for name in _active_claimants(entry):
            usage[name] = usage.get(name, 0) + entry.bytes
    return usage


def guarantee_shortfall(entries: Iterable[IndexEntry], budget: WorkingSetBudget) -> int:
    """The bytes by which the active masters' guarantees exceed the budget, when they do."""
    active = {claim.identity for entry in entries for claim in entry.masters if claim.active}
    return max(len(active) * budget.per_master_guarantee_bytes - budget.max_bytes, 0)


@dataclass(frozen=True)
class MasterUsage:
    """One master's share: the bytes it holds, whether it is active, and its own floor and cap."""

    master: str
    repository: str
    bytes: int
    active: bool
    guarantee_bytes: int
    ceiling_bytes: int


@dataclass(frozen=True)
class BudgetReport:
    """The cache's budget state: what it holds, what it allows, and what the last pass decided."""

    total_bytes: int
    budget_bytes: int
    guarantee_bytes: int
    ceiling_bytes: int
    unattributed_bytes: int
    masters: tuple[MasterUsage, ...]
    shortfall_bytes: int
    over_budget_bytes: int
    recent_decisions: tuple[EvictionDecision, ...]


def report(
    entries: Sequence[IndexEntry],
    budget: WorkingSetBudget,
    recent_decisions: Sequence[EvictionDecision] = (),
) -> BudgetReport:
    """The budget state of the files ``entries`` describe, counted once and once per master."""

    total = sum(entry.bytes for entry in entries)
    held = _master_bytes(entries)
    active = _active_usage(entries)
    repositories = _repositories(entries)
    return BudgetReport(
        total_bytes=total,
        budget_bytes=budget.max_bytes,
        guarantee_bytes=budget.per_master_guarantee_bytes,
        ceiling_bytes=budget.per_master_ceiling_bytes,
        unattributed_bytes=sum(entry.bytes for entry in entries if not entry.masters),
        masters=tuple(
            MasterUsage(
                master=identity,
                repository=repositories[identity],
                bytes=held[identity],
                active=identity in active,
                guarantee_bytes=budget.per_master_guarantee_bytes if identity in active else 0,
                ceiling_bytes=budget.per_master_ceiling_bytes if identity in active else 0,
            )
            for identity in sorted(held)
        ),
        shortfall_bytes=guarantee_shortfall(entries, budget),
        over_budget_bytes=max(total - budget.max_bytes, 0),
        recent_decisions=tuple(recent_decisions),
    )


def _master_bytes(entries: Iterable[IndexEntry]) -> dict[str, int]:
    """Every master's usage: one shared file counts once for each master it serves."""
    held: dict[str, int] = {}
    for entry in entries:
        for identity in {claim.identity for claim in entry.masters}:
            held[identity] = held.get(identity, 0) + entry.bytes
    return held


def _repositories(entries: Iterable[IndexEntry]) -> dict[str, str]:
    """Each identity's repository, for the report's own rows; a bare name names no repository."""
    repositories: dict[str, str] = {}
    for entry in entries:
        for claim in entry.masters:
            repositories.setdefault(claim.identity, claim.repository)
    return repositories
