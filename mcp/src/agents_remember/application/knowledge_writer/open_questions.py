"""A ``raise`` row's question, appended to the leaf's task document through ``task_doc`` (MIK-R14).

:class:`TaskDocOpenQuestions` is the writer's :class:`~.reconsideration.OpenQuestions` over the
task owner. The strict leaf lookup selects the document; ``put_open_question`` reads and
publishes its keyed append/replacement inside the task owner's own publication. Intervening
questions are preserved, reworded reasons replace the earlier text, and ``check`` is a dry run.

Any refusal of the task owner is returned as the reason, never raised, so the writer refuses the
``raise`` and the item stays open. :class:`UnavailableOpenQuestions` is the port when no task owner
can be reached (no MCP authority settings): every question is refused with that reason.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents_remember.application.task_docs.task_doc_publication import run_task_doc_call
from agents_remember.application.task_docs.task_doc_tools import (
    TaskDocCall,
    TaskDocEdit,
    TaskDocTarget,
    task_doc_tool,
)
from agents_remember.errors import AgentsRememberError
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.tasks.leaf_decisions import LeafDocumentUnresolved, strict_leaf_doc

__all__ = ["OwnedOpenQuestionWrite", "TaskDocOpenQuestions", "UnavailableOpenQuestions"]


@dataclass(frozen=True, slots=True)
class OwnedOpenQuestionWrite:
    """Exact pre/post text for one ``openQuestions`` slot mutated by this run."""

    key: str
    prior_text: str | None
    written_text: str


@dataclass(frozen=True)
class TaskDocOpenQuestions:
    """The leaf task document's ``openQuestions``, edited only through ``task_doc``."""

    config: McpRuntimeConfig
    repo_id: str
    contract_path: Path
    task_root: Path
    leaf: str
    _written: list[str] = field(default_factory=list, repr=False, compare=False)
    _owned_changes: list[OwnedOpenQuestionWrite] = field(
        default_factory=list, repr=False, compare=False
    )
    _written_digests: dict[str, tuple[str | None, str]] = field(
        default_factory=dict, repr=False, compare=False
    )

    @property
    def tracks_ownership(self) -> bool:
        return True

    @property
    def destination(self) -> str:
        found = strict_leaf_doc(self.task_root, self.leaf)
        return str(found[0]) if found is not None else str(self.task_root)

    @property
    def written_paths(self) -> tuple[str, ...]:
        return tuple(self._written)

    @property
    def last_owned_changes(self) -> tuple[OwnedOpenQuestionWrite, ...]:
        return tuple(self._owned_changes)

    @property
    def last_written_digests(self) -> Mapping[str, tuple[str | None, str]]:
        return dict(self._written_digests)

    def check(self, key: str, question: str) -> str | None:
        return self._edit({"key": key, "text": question}, dry_run=True)

    def append(self, key: str, question: str) -> str | None:
        return self._edit({"key": key, "text": question}, dry_run=False)

    def append_many(self, raised: list[tuple[str, str]]) -> str | None:
        return self._edit(
            {"questions": [{"key": key, "text": text} for key, text in raised]}, dry_run=False
        )

    def revert_owned(self, changes: Sequence[OwnedOpenQuestionWrite]) -> str | None:
        """Compare-and-swap compensate strictly owned ``openQuestions`` edits via ``task_doc``."""
        if not changes:
            return None

        def _invoke() -> dict[str, Any]:
            current = self._current()
            if isinstance(current, str):
                return {"ok": False, "code": "unresolved", "error": current}
            _doc_path, slug, questions = current
            mutated = False
            for change in reversed(changes):
                match_idx = next(
                    (
                        idx
                        for idx, item in enumerate(questions)
                        if isinstance(item, str) and item == change.written_text
                    ),
                    None,
                )
                if match_idx is None:
                    continue
                if change.prior_text is None:
                    questions.pop(match_idx)
                else:
                    questions[match_idx] = change.prior_text
                mutated = True
            if not mutated:
                return {"ok": True}
            return task_doc_tool(
                self.config,
                TaskDocTarget(self.repo_id, contract_path=str(self.contract_path), slug=slug),
                operation="set_field",
                edit=TaskDocEdit(fields={"openQuestions": questions}),
                call=TaskDocCall(dry_run=False),
            )

        try:
            result = run_task_doc_call(self.config.coordination_root, self.repo_id, _invoke)
        except (AgentsRememberError, ValueError, OSError) as error:
            return f"task_doc refused openQuestions compensation: {error}"
        if result.get("ok") is not True:
            detail = result.get("error") or result.get("detail")
            return f"task_doc refused openQuestions compensation: {result.get('code', 'refused')}: {detail}"
        return None

    def _current(self) -> tuple[Path, str, list[Any]] | str:
        """The leaf document's path, slug, and questions as documents, or why it cannot be read."""

        try:
            found = strict_leaf_doc(self.task_root, self.leaf)
        except LeafDocumentUnresolved as error:
            return str(error)
        if found is None:
            return f"the leaf {self.leaf} has no task document under {self.task_root}"
        path, document = found
        questions = [
            one if isinstance(one, str) else one.model_dump(mode="json", exclude_none=True)
            for one in document.openQuestions
        ]
        return path, path.stem, questions

    def _edit(self, fields: dict[str, Any], *, dry_run: bool) -> str | None:
        if dry_run:
            return self._edit_dry_run(fields)
        self._written.clear()
        self._owned_changes.clear()
        self._written_digests.clear()

        def _invoke() -> dict[str, Any]:
            current = self._current()
            if isinstance(current, str):
                return {"ok": False, "code": "unresolved", "error": current}
            doc_path, slug, pre_questions = current
            pre_by_path = _snapshot_task_doc_digests(doc_path)
            result = task_doc_tool(
                self.config,
                TaskDocTarget(self.repo_id, contract_path=str(self.contract_path), slug=slug),
                operation="put_open_question",
                edit=TaskDocEdit(fields=fields),
                call=TaskDocCall(dry_run=False),
            )
            if result.get("ok") is True:
                self._written[:] = [
                    p
                    for key in ("docPath", "renderedPath")
                    if isinstance(p := result.get(key), str) and p
                ]
                self._owned_changes[:] = _compute_owned_writes(pre_questions, fields)
                self._written_digests.update(_capture_post_write_digests(result, pre_by_path))
            return result

        try:
            result = run_task_doc_call(self.config.coordination_root, self.repo_id, _invoke)
        except (AgentsRememberError, ValueError, OSError) as error:
            return f"task_doc refused the openQuestions edit: {error}"
        if result.get("ok") is not True:
            return f"task_doc refused the openQuestions edit: {result.get('code', 'refused')}: {result.get('error') or result.get('detail')}"
        return None

    def _edit_dry_run(self, fields: dict[str, Any]) -> str | None:
        current = self._current()
        if isinstance(current, str):
            return current
        _doc_path, slug, _questions = current
        try:
            result = task_doc_tool(
                self.config,
                TaskDocTarget(self.repo_id, contract_path=str(self.contract_path), slug=slug),
                operation="put_open_question",
                edit=TaskDocEdit(fields=fields),
                call=TaskDocCall(dry_run=True),
            )
        except (AgentsRememberError, ValueError, OSError) as error:
            return f"task_doc refused the openQuestions edit: {error}"
        if result.get("ok") is not True:
            return f"task_doc refused the openQuestions edit: {result.get('code', 'refused')}: {result.get('error') or result.get('detail')}"
        return None


def _snapshot_task_doc_digests(doc_path: Path) -> dict[str, str]:
    pre_by_path: dict[str, str] = {}
    for cand in (doc_path, doc_path.with_suffix(".md")):
        resolved = cand.resolve(strict=False)
        if resolved.is_file():
            pre_by_path[resolved.as_posix()] = hashlib.sha256(resolved.read_bytes()).hexdigest()
    return pre_by_path


def _capture_post_write_digests(
    result: Mapping[str, Any], pre_by_path: Mapping[str, str]
) -> dict[str, tuple[str | None, str]]:
    digests: dict[str, tuple[str | None, str]] = {}
    for key in ("docPath", "renderedPath"):
        if isinstance(raw_p := result.get(key), str) and raw_p:
            rp = Path(raw_p).resolve(strict=False)
            post_sha = hashlib.sha256(rp.read_bytes()).hexdigest()
            digests[rp.as_posix()] = (pre_by_path.get(rp.as_posix()), post_sha)
    return digests


def _compute_owned_writes(
    pre_questions: Sequence[Any], fields: dict[str, Any]
) -> list[OwnedOpenQuestionWrite]:
    supplied = fields.get("questions", [fields])
    if not isinstance(supplied, list):
        return []
    sim = list(pre_questions)
    changes: list[OwnedOpenQuestionWrite] = []
    for item in supplied:
        if not isinstance(item, dict):
            continue
        key, text = item.get("key"), item.get("text")
        if not isinstance(key, str) or not isinstance(text, str):
            continue
        match_idx = next(
            (idx for idx, q in enumerate(sim) if isinstance(q, str) and q.startswith(key)),
            None,
        )
        prior_text = sim[match_idx] if match_idx is not None else None
        if match_idx is None:
            sim.append(text)
        else:
            sim[match_idx] = text
        if prior_text != text:
            changes.append(
                OwnedOpenQuestionWrite(key=key, prior_text=prior_text, written_text=text)
            )
    return changes


@dataclass(frozen=True)
class UnavailableOpenQuestions:
    """No task owner can be reached: every question is refused, naming why."""

    reason: str

    @property
    def tracks_ownership(self) -> bool:
        return False

    @property
    def last_owned_changes(self) -> tuple[OwnedOpenQuestionWrite, ...]:
        return ()

    @property
    def last_written_digests(self) -> Mapping[str, tuple[str | None, str]]:
        return {}

    def check(self, key: str, question: str) -> str | None:
        del key, question
        return self.reason

    def append(self, key: str, question: str) -> str | None:
        del key, question
        return self.reason

    def append_many(self, raised: list[tuple[str, str]]) -> str | None:
        del raised
        return self.reason

    def revert_owned(self, changes: Sequence[OwnedOpenQuestionWrite]) -> str | None:
        del changes
        return self.reason
