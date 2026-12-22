"""MIK-R22's cross-file rules: markers and references, record links, families and anchor paths.

None of these rules reads a history file: its anchors and subjects are historical (rule 7).

* **Rule 3, markers.** Every unescaped ``[n]`` marker of an onboarding Markdown file has a reference
  in its sidecar, and every reference is used. A Markdown file without a sidecar -- a record's
  Markdown included -- has no markers. A file sidecar holding only realization or proof entries
  needs no Markdown. A file sidecar with references needs its Markdown card; a missing card is
  migration debt (``migration_debt``, MIK-R53 rule 10). A route sidecar sits beside its ``overview.md``.
* **Rule 3, record links.** Every record ID a sidecar reference, a sidecar entry or a record's
  ``links`` and ``supersedes`` names exists in the tree. Records are never deleted, so a retired
  record still resolves.
* **Rule 3, relations.** Every relation is admitted for its record kind.
* **Rule 3, unresolved targets** are conversion-written migration debt (``migration_debt``).
* **Rule 5, families.** Every member ID exists.
* **Rule 6, anchor paths.** An anchor is checked for path existence in the paired code tree only
  when no comparison base holds an equal anchor for the same entry (by entry ID) or the same
  reference target (in the same sidecar). A carried anchor whose path is absent refuses at every
  commit and landing route and reports only at a sync merge (``merge_reports``, MIK-R53 rule
  10), so the stalest knowledge can still be merged and repaired.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from agents_remember.memory_quality.knowledge_validator.markers import Marker, find_markers
from agents_remember.memory_quality.knowledge_validator.parsed import (
    RecordFile,
    SidecarFile,
    parse_sidecars_leniently,
    parse_tree,
)
from agents_remember.memory_quality.knowledge_validator.registry import (
    Finding,
    ValidationContext,
    ValidationRule,
    anchor_key,
    debt_report_note,
    debt_reports_at,
    merge_report_note,
    merge_reports_at,
    register_rule,
    sidecar_entries,
)
from agents_remember.memory_quality.knowledge_validator.trees import CodeTree, KnowledgeTree
from agents_remember.models.knowledge_files.shapes import (
    ROUTE_TARGET_PREFIX,
    AnchorTarget,
    IdTarget,
    UnresolvedTarget,
)
from agents_remember.models.knowledge_files.sidecars import FileSidecar, RealizationEntry

_ESCAPE_HINT = (
    "write it as \\[n] or put it in a fenced code block or a code span if it is not a marker"
)


def _unpaired_marker_message(marker: Marker, sidecar: SidecarFile | None) -> str | None:
    if not marker.valid:
        return f"[{marker.number}] is not a reference number; {_ESCAPE_HINT}"
    if sidecar is None:
        return f"marker [{marker.number}] in a Markdown file without a sidecar; {_ESCAPE_HINT}"
    if marker.number not in sidecar.sidecar.references:
        return f"marker [{marker.number}] has no reference in {sidecar.path}"
    return None


def _markdown_findings(path: str, text: str, sidecar: SidecarFile | None) -> Iterator[Finding]:
    markers = find_markers(text)
    for marker in markers:
        message = _unpaired_marker_message(marker, sidecar)
        if message is not None:
            yield Finding(path, f"line {marker.line}", message)
    if sidecar is None:
        return
    used = {marker.number for marker in markers if marker.valid}
    for number in sorted(set(sidecar.sidecar.references) - used, key=int):
        yield Finding(
            sidecar.path, f"references.{number}", f"reference {number} is never used in {path}"
        )


def check_markers(context: ValidationContext) -> Iterator[Finding]:
    by_markdown = {sidecar.markdown_path: sidecar for sidecar in context.parsed.sidecars}
    for sidecar in context.parsed.sidecars:
        if sidecar.markdown_path in context.parsed.markdown:
            continue
        if isinstance(sidecar.sidecar, FileSidecar):
            for number in sorted(sidecar.sidecar.references, key=int):
                yield Finding(
                    sidecar.path,
                    f"references.{number}",
                    "a file sidecar without Markdown holds no references (MIK-R21 rule 5)",
                )
        else:
            yield Finding(sidecar.path, "", f"a route sidecar sits beside {sidecar.markdown_path}")
    for path, text in sorted(context.parsed.markdown.items()):
        sidecar = by_markdown.get(path)
        paired_json = f"{path.removesuffix('.md')}.json"
        if (
            sidecar is None
            and path.startswith("onboarding/")
            and paired_json in context.candidate.files
        ):
            continue  # the sidecar does not parse; its shape violation is reported instead
        yield from _markdown_findings(path, text, sidecar)


def _base_sidecars_without_markdown(
    bases: Iterable[KnowledgeTree],
) -> tuple[frozenset[str], frozenset[str]]:
    """The file sidecar paths a comparison base holds without Markdown.

    Returns every such path and, separately, those whose base sidecar carries references. A
    candidate that adds references to a base sidecar without Markdown is a new reference finding,
    not a carried one.
    """

    missing: set[str] = set()
    referencing: set[str] = set()
    for base in bases:
        parsed = parse_tree(base)
        for sidecar in parsed.sidecars:
            if (
                isinstance(sidecar.sidecar, FileSidecar)
                and sidecar.markdown_path not in parsed.markdown
            ):
                missing.add(sidecar.path)
                if sidecar.sidecar.references:
                    referencing.add(sidecar.path)
    return frozenset(missing), frozenset(referencing)


def check_sidecar_without_markdown(context: ValidationContext) -> Iterator[Finding]:
    missing = [
        sidecar
        for sidecar in context.parsed.sidecars
        if isinstance(sidecar.sidecar, FileSidecar)
        and sidecar.markdown_path not in context.parsed.markdown
    ]
    if not missing:
        return
    if (
        context.artifacts is not None
        and context.artifacts.base_sidecars_without_markdown is not None
    ):
        carried_paths, reference_carried_paths = context.artifacts.base_sidecars_without_markdown
    else:
        carried_paths, reference_carried_paths = _base_sidecars_without_markdown(context.bases)
    migration = context.migration
    for sidecar in missing:
        if sidecar.sidecar.references:
            carried = sidecar.path in reference_carried_paths
            message = "file sidecar references need their Markdown card (MIK-R21 rule 5)"
        elif sidecar.path in carried_paths:
            carried = True
            message = (
                "carried file sidecar without Markdown: its entries wait for a curator to re-home "
                "or retire them (MIK-R21 rule 5)"
            )
        else:
            if not (context.conversion or context.conversion_debt):
                continue
            carried = False
            message = (
                "file sidecar without Markdown in a conversion: its entries wait for a curator "
                "to re-home or retire them (MIK-R21 rule 5)"
            )
        if debt_reports_at(context, carried=carried):
            message += f"; {debt_report_note(migration)}"
        yield Finding(
            sidecar.path,
            "",
            message,
            carried=carried,
        )


def _missing(context: ValidationContext, path: str, field: str, target: str) -> Iterator[Finding]:
    if target not in context.record_ids:
        yield Finding(path, field, f"{target} names no record in this tree")


def _sidecar_record_links(context: ValidationContext, sidecar: SidecarFile) -> Iterator[Finding]:
    for number, reference in sidecar.sidecar.references.items():
        for index, target in enumerate(reference.targets):
            if isinstance(target, IdTarget):
                field = f"references.{number}.targets.{index}.id"
                yield from _missing(context, sidecar.path, field, target.id)
    for entry in sidecar_entries(sidecar):
        kind = "realizes" if isinstance(entry, RealizationEntry) else "proves"
        yield from _missing(context, sidecar.path, f"{kind}.{entry.id}.invariant", entry.invariant)


def _record_links(context: ValidationContext, record: RecordFile) -> Iterator[Finding]:
    for index, superseded in enumerate(getattr(record.record, "supersedes", ())):
        yield from _missing(context, record.path, f"supersedes.{index}", superseded)
    for index, link in enumerate(getattr(record.record, "links", ())):
        if isinstance(link.target, str) and not link.target.startswith(ROUTE_TARGET_PREFIX):
            yield from _missing(context, record.path, f"links.{index}.target", link.target)


def check_record_links(context: ValidationContext) -> Iterator[Finding]:
    for sidecar in context.parsed.sidecars:
        yield from _sidecar_record_links(context, sidecar)
    for record in context.parsed.records:
        yield from _record_links(context, record)


def check_relations(context: ValidationContext) -> Iterator[Finding]:
    """Relations are admitted per record kind; a disallowed one is found while parsing."""

    for problem in context.parsed.problems:
        if problem.category == "relation":
            yield Finding(problem.path, problem.field, problem.message)


def _base_unresolved_targets(
    bases: Iterable[KnowledgeTree],
    *,
    lenient_base_sidecars: Iterable[Iterable[SidecarFile]] | None = None,
) -> frozenset[tuple[str, str]]:
    """``(sidecar path, target text)`` of every unresolved target a comparison base holds."""

    found: set[tuple[str, str]] = set()
    groups = (
        (parse_sidecars_leniently(base) for base in bases)
        if lenient_base_sidecars is None
        else lenient_base_sidecars
    )
    for sidecars in groups:
        for sidecar in sidecars:
            for reference in sidecar.sidecar.references.values():
                for target in reference.targets:
                    if isinstance(target, UnresolvedTarget):
                        found.add((sidecar.path, target.text))
    return frozenset(found)


def check_unresolved_targets(context: ValidationContext) -> Iterator[Finding]:
    unresolved = [
        (sidecar.path, number, index, target.text)
        for sidecar in context.parsed.sidecars
        for number, reference in sidecar.sidecar.references.items()
        for index, target in enumerate(reference.targets)
        if isinstance(target, UnresolvedTarget)
    ]
    if not unresolved:
        return
    lenient_bases = None if context.artifacts is None else context.artifacts.lenient_base_sidecars
    carried_targets = _base_unresolved_targets(context.bases, lenient_base_sidecars=lenient_bases)
    migration = context.migration
    for sidecar_path, number, index, text in unresolved:
        carried = (sidecar_path, text) in carried_targets
        message = f"unresolved reference target: {text}"
        if debt_reports_at(context, carried=carried):
            message += f"; {debt_report_note(migration)}"
        yield Finding(
            sidecar_path,
            f"references.{number}.targets.{index}",
            message,
            carried=carried,
        )


def check_family_members(context: ValidationContext) -> Iterator[Finding]:
    for record in context.parsed.records:
        for index, member in enumerate(getattr(record.record, "members", ())):
            yield from _missing(context, record.path, f"members.{index}", member)


@dataclass(frozen=True)
class _SidecarAnchor:
    sidecar: str
    field: str
    path: str
    carried: bool


def _sidecar_anchors(context: ValidationContext) -> Iterator[_SidecarAnchor]:
    carried = context.base_anchors
    for sidecar in context.parsed.sidecars:
        for number, reference in sidecar.sidecar.references.items():
            for index, target in enumerate(reference.targets):
                if not isinstance(target, AnchorTarget):
                    continue
                key = anchor_key(target.anchor, sidecar)
                yield _SidecarAnchor(
                    sidecar.path,
                    f"references.{number}.targets.{index}.anchor.path",
                    target.anchor.path or sidecar.sidecar.path,
                    carried.carries_reference(sidecar.path, key),
                )
        for entry in sidecar_entries(sidecar):
            key = anchor_key(entry.anchor, sidecar)
            kind = "realizes" if isinstance(entry, RealizationEntry) else "proves"
            yield _SidecarAnchor(
                sidecar.path,
                f"{kind}.{entry.id}.anchor",
                sidecar.sidecar.path,
                carried.carries_entry(entry.id, key),
            )


def _is_anchored_memory_only_doc(
    context: ValidationContext, sidecar: SidecarFile, code: CodeTree
) -> bool:
    """Whether ``sidecar`` is a non-source onboarding doc (entity catalog or memory-only note).

    Such documents share ``ar-onboarding-file/v1`` with file-level source cards because
    ``ar-onboarding-route/v1`` is reserved for route overviews. They carry their paired Markdown,
    hold no realization or proof entries (which implicitly anchor on ``sidecar.path``), and cite
    at least one code/test anchor with every anchor naming an explicit regular repository file.
    """

    model = sidecar.sidecar
    if not isinstance(model, FileSidecar):
        return False
    if sidecar.markdown_path not in context.parsed.markdown:
        return False
    if model.realizes or model.proves:
        return False
    has_explicit_anchor = False
    for reference in model.references.values():
        for target in reference.targets:
            if not isinstance(target, AnchorTarget):
                continue
            if target.anchor.path is None or not code.has_file(target.anchor.path):
                return False
            has_explicit_anchor = True
    return has_explicit_anchor


def _new_orphan_file_sidecars(context: ValidationContext, code: CodeTree) -> Iterator[Finding]:
    """Refuse newly added file sidecars whose declared source path is absent or non-regular."""

    if not context.bases:
        return
    for sidecar in context.parsed.sidecars:
        if not isinstance(sidecar.sidecar, FileSidecar):
            continue
        if any(sidecar.path in base.files for base in context.bases):
            continue
        source = sidecar.sidecar.path
        if code.has_file(source) or _is_anchored_memory_only_doc(context, sidecar, code):
            continue
        yield Finding(
            sidecar.path,
            "path",
            f"newly added file-level onboarding card names missing or non-regular source "
            f"{source} in the paired code tree {code.label}",
        )


def check_anchor_paths(context: ValidationContext) -> Iterator[Finding]:
    code = context.code
    if context.conversion or code is None:
        return
    yield from _new_orphan_file_sidecars(context, code)
    if context.artifacts is not None and context.artifacts.absent_sidecar_anchors is not None:
        for anchor in context.artifacts.absent_sidecar_anchors:
            if not anchor.carried:
                yield Finding(
                    anchor.sidecar,
                    anchor.field,
                    f"{anchor.path} does not exist in the paired code tree {code.label}",
                )
        return
    for anchor in _sidecar_anchors(context):
        if not anchor.carried and not code.has_file(anchor.path):
            yield Finding(
                anchor.sidecar,
                anchor.field,
                f"{anchor.path} does not exist in the paired code tree {code.label}",
            )


def check_carried_stale(context: ValidationContext) -> Iterator[Finding]:
    code = context.code
    if code is None:
        return
    reporting = merge_reports_at(context)
    if context.artifacts is not None and context.artifacts.absent_sidecar_anchors is not None:
        for anchor in context.artifacts.absent_sidecar_anchors:
            if anchor.carried:
                message = (
                    f"carried anchor names {anchor.path}, absent from {code.label}: a stale entry "
                    "(MIK-R03) or stale reference (MIK-R24 rule 5), for the maintenance pass"
                )
                if reporting:
                    message += f"; {merge_report_note(context)}"
                yield Finding(anchor.sidecar, anchor.field, message)
        return
    for anchor in _sidecar_anchors(context):
        if anchor.carried and not code.has_file(anchor.path):
            message = (
                f"carried anchor names {anchor.path}, absent from {code.label}: a stale entry "
                "(MIK-R03) or stale reference (MIK-R24 rule 5), for the maintenance pass"
            )
            if reporting:
                message += f"; {merge_report_note(context)}"
            yield Finding(
                anchor.sidecar,
                anchor.field,
                message,
            )


REFERENCE_RULES = (
    ValidationRule(
        "R22.3-markers", "MIK-R22 rule 3", "markers and references match", check_markers
    ),
    ValidationRule(
        "R22.3-sidecar-without-markdown",
        "MIK-R22 rule 3 (MIK-R21 rule 5)",
        "a carried sidecar without Markdown, or references without their card, is migration debt",
        check_sidecar_without_markdown,
        migration_debt=True,
    ),
    ValidationRule(
        "R22.3-record-links", "MIK-R22 rule 3", "referenced record IDs exist", check_record_links
    ),
    ValidationRule(
        "R22.3-relations", "MIK-R22 rule 3", "relations are admitted per kind", check_relations
    ),
    ValidationRule(
        "R22.3-unresolved-target",
        "MIK-R22 rule 3",
        "unresolved reference targets are migration debt",
        check_unresolved_targets,
        migration_debt=True,
    ),
    ValidationRule(
        "R22.5-family-members", "MIK-R22 rule 5", "family members exist", check_family_members
    ),
    ValidationRule(
        "R22.6-anchor-path",
        "MIK-R22 rule 6",
        "added anchors name existing paths",
        check_anchor_paths,
    ),
    ValidationRule(
        "R22.6-carried-stale",
        "MIK-R22 rule 6",
        "carried anchors at absent paths refuse, merge_reports",
        check_carried_stale,
        writer_reports=True,
        merge_reports=True,
    ),
)

for _rule in REFERENCE_RULES:
    register_rule(_rule)
