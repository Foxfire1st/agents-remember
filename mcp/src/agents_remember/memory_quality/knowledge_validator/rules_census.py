"""MIK-R20's census rules, registered with the validator (MIK-R22 rule 9).

The checks themselves are :mod:`agents_remember.memory_quality.knowledge_census.checks`; this module
runs them once per validation and hands each registered rule its own findings. Record existence
(``R20.2-claim-records``) uses the validator's record IDs, so an unparseable record still resolves.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

from agents_remember.memory_quality.knowledge_census.checks import (
    CENSUS_RULES,
    check_censuses,
)
from agents_remember.memory_quality.knowledge_validator.registry import (
    Finding,
    ValidationContext,
    ValidationRule,
    register_rule,
)


def _rule_check(rule_id: str) -> Callable[[ValidationContext], Iterator[Finding]]:
    def check(context: ValidationContext) -> Iterator[Finding]:
        if context.artifacts is not None:
            yield from context.artifacts.census_findings_by_rule.get(rule_id, ())
            return
        for finding in check_censuses(
            context.candidate.files,
            bases=[base.files for base in context.bases],
            record_ids=context.record_ids,
        ):
            if finding.rule == rule_id:
                yield Finding(finding.path, finding.field, finding.message)

    return check


CENSUS_VALIDATION_RULES = tuple(
    register_rule(ValidationRule(rule_id, owner, summary, _rule_check(rule_id)))
    for rule_id, (owner, summary) in CENSUS_RULES.items()
)
