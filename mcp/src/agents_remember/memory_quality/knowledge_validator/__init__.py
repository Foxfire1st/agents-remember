"""The mandatory knowledge validator (MIK-R22): integrity at the commit boundary.

Text files are the source of truth for knowledge (D18), so integrity is checked where memory is
committed instead of by database constraints. One module, one rule registry:

* :mod:`.trees` -- the inputs: a memory tree's knowledge files and the paired code tree's paths;
* :mod:`.parsed` -- every file read once through the MIK-R21 / MIK-R07 models;
* :mod:`.markers` -- the ``[n]`` markers of a Markdown file;
* :mod:`.registry` -- the rule registry (rule 9) and the context every rule reads;
* :mod:`.rules_references` -- MIK-R22 rules 3, 5 and 6: markers, record links, families and anchor
  paths;
* :mod:`.rules_reference_anchors` -- MIK-R198 rule 5: every code or test reference anchor must name
  the blob of its source path in the exact paired code tree and resolve there to its recorded
  content identity, refusing publication and reporting only a writer input or a sync merge;
* :mod:`.family_routes` and :mod:`.rules_routes` -- MIK-R04's family routes: Coverage, Non-empty,
  the reported states and the mechanical route suggestion;
* :mod:`.rules_admission` -- MIK-R27's admission rule: refused on a new record, and the count
  of records still ``legacy-unassessed``; an existing record whose criterion no longer holds and
  the legacy count carry MIK-R53's report reasons;
* :mod:`.rules_decisions` -- MIK-R13's decision content rules: alternatives, ``reconsider_when``,
  ``superseded`` never stored, ``reconsider_on`` indexes, and the governs links every commit
  route refuses;
* :mod:`.rules_reconsideration` -- MIK-R14's guard: an alternative a ``reconsider_on`` link
  addresses keeps its index, so a reorder never silently retargets the link;
* :mod:`.rules_history` -- MIK-R09's rule on history rows that are not frozen: their subjects name
  records and their covered entries' ``after`` anchors are the tree's; and MIK-R48's rule on family
  judgments published by the route: a new or edited changed family row records its effect and own
  revision;
* :mod:`.rules_overviews` -- MIK-R80's overview order: the purpose first under a fixed heading,
  no section named after a leaf or a date, and every citation line together at the end;
* :mod:`.validator` -- :func:`validate_tree`, rule 8's applicability and
  :func:`require_valid_commit`;
* :mod:`.commit_route` -- the Git adapter a commit route calls through the worktree port.

The validator judges no meaning (Doc13): whether a statement is true, or a realization really
enforces its invariant, is the curator's and the reviewer's. Whether an anchor's content still
matches the code is currentness (MIK-R03), not validity.
"""

from __future__ import annotations

from agents_remember.memory_quality.knowledge_validator.registry import (
    Finding,
    ValidationContext,
    ValidationRule,
    merge_reported_rule_ids,
    register_rule,
    registered_rules,
    writer_reported_rule_ids,
)
from agents_remember.memory_quality.knowledge_validator.report import (
    KnowledgeValidationError,
    ValidationReport,
    Violation,
)
from agents_remember.memory_quality.knowledge_validator.shared_parses import CallParsePool
from agents_remember.memory_quality.knowledge_validator.trees import (
    CodeDirectory,
    CodePathSet,
    CodeTree,
    KnowledgeTree,
    code_tree_from_git,
    is_excluded_from_knowledge,
    knowledge_tree_from_directory,
    knowledge_tree_from_git,
)
from agents_remember.memory_quality.knowledge_validator.validator import (
    require_valid_commit,
    validate_tree,
    validation_applies,
)

__all__ = [
    "CallParsePool",
    "CodeDirectory",
    "CodePathSet",
    "CodeTree",
    "Finding",
    "KnowledgeTree",
    "KnowledgeValidationError",
    "ValidationContext",
    "ValidationReport",
    "ValidationRule",
    "Violation",
    "code_tree_from_git",
    "is_excluded_from_knowledge",
    "knowledge_tree_from_directory",
    "knowledge_tree_from_git",
    "merge_reported_rule_ids",
    "register_rule",
    "registered_rules",
    "require_valid_commit",
    "validate_tree",
    "validation_applies",
    "writer_reported_rule_ids",
]
