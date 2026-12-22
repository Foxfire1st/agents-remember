"""The fixture world and the checks every first-message test drives (MIK-R193).

A role's first message is read again from cache on every turn of its life, so it carries the
role's instructions and a projected hand-over only, names the file beside it that holds the
complete hand-over, and says nothing twice. :class:`FirstMessageMatrixBase` builds one real
first message through the product's own start path and checks rules 1, 3, 5, 6 and 7 on it; the
test modules beside this one hold the cases.
"""

from __future__ import annotations

import hashlib
import json
import re
import unittest
import uuid
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest.mock import patch

from _user_settings_guard import user_settings_path_for_write
from agents_remember.application.role_launch_context import (
    LEAF_ROLES,
    PARENTLESS_START_SELECTIONS,
    TASKLESS_ROLES,
)
from agents_remember.application.worktree_services import build_default_worktree_services
from agents_remember.cli import (
    paseo_bridge,
    paseo_catalog_reader,
    paseo_launch,
    paseo_status,
    role_launch_receipts,
    role_launch_routes,
    role_launch_workspace,
)
from agents_remember.cli.paseo_launch import StartingAgent
from agents_remember.cli.role_brief_message import (
    HANDOVER_HEADING,
    LAUNCH_CONTEXT_HEADING,
    SHARED_BLOCK_HEADING,
)
from agents_remember.cli.role_handover_artifacts import resolve_handover_envelope
from agents_remember.cli.role_handover_file import planned_handover_file
from agents_remember.cli.role_handover_projection import (
    FILE_ONLY_FIELDS,
    FILE_ONLY_NESTED,
    PROJECTION_FIELDS,
    PROJECTION_FILE_FIELD,
    WORKSPACE_FIELDS,
    project_handover,
    projection_text,
    projection_tokens,
)
from agents_remember.cli.role_launch_preparation import (
    ROLE_START_OPERATIONS,
    SPLIT_WORK_DIRECTION,
)
from agents_remember.kernel.harnesses import HARNESS_IDS
from agents_remember.kernel.primitives import checkout_coordination
from agents_remember.kernel.primitives.paseo_host_contract import PASEO_VERSION
from agents_remember.kernel.primitives.runtime_config import load_config
from agents_remember.models.role_identity import canonical_role
from agents_remember.models.role_launcher import LauncherRole, RoleDispatchRequest, RoleSelection
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks import TaskDocument, write_task_doc
from agents_remember.worktrees.services import bind_worktree_services, reset_worktree_services
from agents_remember.worktrees.task_document_copies import prepare_task_document_copies
from paseo_launch_test_support import prepare_host
from test_paseo_launch import FakeRuntime
from test_worktree_support import FixtureNames, open_external_contract_fixture

# The harness list of the test's settings fixture: the built-in ids and the id it adds under
# ``orchestration.harnesses``.
FIXTURE_HARNESSES: tuple[str, ...] = (*HARNESS_IDS, "hermes")
# The settings' launch choice of every role, and the step-up row beside it. The step-up names a
# stronger model of the same harness, as a user's settings would.
ROLE_MODEL = "m-1"
STEP_UP_MODEL = "step-up-model"
# The budget registry this repository ships; its ``handover`` section is rule 5's record.
BUDGETS_PATH = (
    Path(__file__).resolve().parents[2] / "skills/l-01-agent-lifecycles/capsule-budgets.json"
)

# Rule 5's fixed root: a projection is counted with the shape a real coordination root has, so
# the count does not move with the test's temporary folder.
FIXED_ROOT = "/home/user/projects/ar-coordination"
# Below that root the fixture's repository, task, leaf and packet names are as long as this
# master's own (rule 5), so the measured projection has the shape a real launch carries.
FIXTURE_REPO = "agents-remember"
FIXTURE_TASK = "260928_maintained-invariant-knowledge"
FIXTURE_MASTER = "260713_improved-agentic-system"
# The rule's own example of a below-root name (worktrees/agents-remember/260928-mik-l89-ar/260928-mik-l89).
FIXTURE_LEAF = "260928-mik-l89"
FIXTURE_SPRINT = "260713_improved-agentic-system"
PACKET = "MIK-R{}03d-v1-a-roles-first-message-holds-what-it-needs-at-once.md"


def _packet_name(number: int) -> str:
    """One requirement packet's file name, at the length the real packets have."""

    return f"MIK-R{number:03d}-v1-a-roles-first-message-holds-what-it-needs-at-once.md"


HARNESS_CATALOG: dict[str, Any] = {
    "runtime": {"serverId": "srv_configured", "version": PASEO_VERSION},
    "providers": [
        {
            "id": harness,
            "label": harness.title(),
            "modes": [],
            "models": [
                {
                    "id": ROLE_MODEL,
                    "label": "Model one",
                    "efforts": [{"id": "low", "label": "Low"}],
                },
                {
                    "id": STEP_UP_MODEL,
                    "label": "Model two",
                    "efforts": [{"id": "low", "label": "Low"}],
                },
            ],
        }
        for harness in FIXTURE_HARNESSES
    ],
}


class _CatalogRuntime(FakeRuntime):
    """The fake host, offering one provider for every harness the fixture names."""

    def _catalog(self, _payload: dict[str, Any]) -> dict[str, Any]:
        return HARNESS_CATALOG

    def _daemon_config(self, _payload: dict[str, Any]) -> dict[str, Any]:
        return {"config": {"providers": {}}}

    def _agent_send(self, payload: dict[str, Any]) -> dict[str, Any]:
        agent = self.agents.get(payload["agentId"])
        if agent is None:
            delivery: dict[str, Any] = {
                "delivered": False,
                "refused": "not-found",
                "detail": "the host has no such agent",
            }
        elif agent["archivedAt"]:
            delivery = {
                "delivered": False,
                "refused": "archived",
                "detail": "the agent is archived",
            }
        elif agent["status"] == "running":
            delivery = {
                "delivered": False,
                "refused": "busy",
                "detail": "the agent is in a turn",
            }
        else:
            agent.setdefault("received", []).append((payload["messageId"], payload["text"]))
            agent.setdefault("timeline", []).append(payload["messageId"])
            agent["status"] = "running"
            delivery = {"delivered": True, "taken": "started", "turnId": "turn-1"}
        return {"serverId": "srv_configured", "delivery": delivery}

    def _role_profiles(self, _payload: dict[str, Any]) -> dict[str, Any]:
        """The host knows no role profile: the settings' own choices apply."""

        return {
            "serverId": "srv_configured",
            "profiles": [],
            "readAt": "2026-10-21T10:00:00.000Z",
        }


class _Recorded:
    """The hand-over objects the launch handed to its file writer, by request id."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, Any]] = {}

    def record(self, report_path: str, handover: dict[str, Any]):
        self.objects[str(handover["requestId"])] = handover
        return planned_handover_file(report_path, handover)

    def of(self, receipt: dict[str, Any]) -> dict[str, Any]:
        return self.objects[receipt["requestId"]]


def _projection_of(message: str) -> dict[str, Any]:
    """The hand-over projection a message carries, or an empty object when it carries none."""

    _head, heading, projection_part = message.rpartition(f"{HANDOVER_HEADING}\n")
    if not heading:
        return {}
    decoded, _end = json.JSONDecoder().raw_decode(projection_part)
    return decoded


def _message_key(message: str) -> str:
    """A message's identity for the send-boundary record."""

    return hashlib.sha256(message.encode("utf-8")).hexdigest()


def _common_prefix(left: str, right: str) -> int:
    """How many characters two strings share from their start."""

    limit = min(len(left), len(right))
    at = 0
    while at < limit and left[at] == right[at]:
        at += 1
    return at


def _operation_of(role: str) -> str:
    """The capsule operation a started role runs, from the code's own table."""

    if role in ROLE_START_OPERATIONS:
        return ROLE_START_OPERATIONS[cast(LauncherRole, canonical_role(role))]
    return ROLE_START_OPERATIONS["investigator"]


def _passages(text: str) -> dict[tuple[str, ...], int]:
    """Every window of 40 words of ``text``, with how often it occurs."""

    words = text.split()
    windows: dict[tuple[str, ...], int] = {}
    for start in range(len(words) - 39):
        window = tuple(words[start : start + 40])
        windows[window] = windows.get(window, 0) + 1
    return windows


def _code_names(text: str) -> set[str]:
    """The code-font names of a compiled capsule or the brief's opening."""

    names: set[str] = set()
    for span in re.findall(r"`([^`\n]+)`", text):
        for part in span.split():
            candidate = part.strip(".,;:'\"()[]")
            if candidate:
                names.add(candidate)
    return names


def _lookup(container: dict[str, Any], path: str) -> tuple[bool, Any]:
    """Whether a dotted path with optional ``[index]`` resolves, and what it holds."""

    current: Any = container
    for part in re.split(r"\.(?![^\[]*\])", path):
        indexed = re.fullmatch(r"([A-Za-z0-9_]+)\[(\d+)\]", part)
        key = indexed[1] if indexed else part
        if not isinstance(current, dict) or key not in current:
            return False, None
        current = current[key]
        if indexed:
            position = int(indexed[2])
            if not isinstance(current, list) or position >= len(current):
                return False, None
            current = current[position]
    return True, current


def _absolute_paths(text: str) -> list[str]:
    """Every absolute path a message states in running text: one component or more."""

    found = re.findall(r"(?<![\w/.])/[\w.@+~-]+(?:/[\w.@+~-]+)*", text)
    return [path.rstrip(".") for path in found if path not in {"/", "//"}]


def _string_values(value: Any) -> Iterator[str]:
    """Every string a JSON value holds, however deeply it is nested."""

    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _string_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _string_values(item)


def _quoted_spans(text: str) -> list[str]:
    """Every backticked or double-quoted span of a message, which may hold a path with spaces."""

    return [*re.findall(r"`([^`\n]+)`", text), *re.findall(r'"([^"\n]+)"', text)]


def _emitted_paths(message: str, projection: dict[str, Any]) -> set[str]:
    """Every absolute path the message puts before its reader, however it is spelled.

    A path is read whole wherever the message delimits it — a backticked or quoted span is taken
    as the path it holds, so one containing a space is checked as written, not cut at the space.
    The structured values are read as they stand for the same reason, and running text is read for
    the paths no delimiter carries.
    """

    paths = set(_absolute_paths(message))
    for span in _quoted_spans(message):
        if span.startswith("/"):
            paths.add(span.rstrip(".,;:"))
    paths.update(
        text for text in _string_values(projection) if text.startswith("/") and "\n" not in text
    )
    return paths


def _missing_paths(message: str, projection: dict[str, Any]) -> list[str]:
    """Every absolute path the message emits that is not there, but the ones it writes."""

    written = [
        projection.get("taskReportPath"),
        projection.get("canonicalTaskReportPath"),
        (projection.get("workspace") or {}).get("taskReportRoot"),
        (projection.get("workspace") or {}).get("taskReportAccessRoot"),
    ]
    # A successor line names the earlier report paths it takes over: the predecessor's, not this
    # launch's.
    successor = message.partition("Successor start:")[2]
    earlier = set(_emitted_paths(successor.split("Take over from what is written there.")[0], {}))
    missing = []
    for path in sorted(_emitted_paths(message, projection)):
        if path in earlier:
            continue
        if any(folder and (path == folder or path.startswith(f"{folder}/")) for folder in written):
            continue
        if not Path(path).exists():
            missing.append(path)
    return missing


def _unreachable(opening: str, projection: dict[str, Any], handover: dict[str, Any]) -> list[str]:
    """The code-font names of the opening that stand in neither the projection nor the file.

    A name counts only when it starts at a field the hand-over object itself has (or at the
    projection's own file field): every other backticked name is a tool's answer field or a tool
    name, not a hand-over value.
    """

    roots = set(handover) | {PROJECTION_FILE_FIELD}
    missing = []
    for name in sorted(_code_names(opening)):
        head = name.split(".", 1)[0].split("[", 1)[0]
        if head not in roots:
            continue
        if _lookup(projection, name)[0]:
            continue
        if not _lookup(handover, name)[0]:
            missing.append(name)
    return missing


def _long_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if len(value) > 200 else []
    if isinstance(value, dict):
        return [text for item in value.values() for text in _long_strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _long_strings(item)]
    return []


def _may_repeat(text: str) -> bool:
    """Absolute paths and task-document references may stand in two places of a projection."""

    return text.startswith("/") or ("/" in text and text.endswith(".json"))


class FirstMessageMatrixBase(unittest.TestCase):
    """MIK-R193 rules 1, 3, 5, 6 and 7: the real first message of every allowed start."""

    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        with patch.dict(checkout_coordination._declared, {"mode": "test"}):
            self.contract = open_external_contract_fixture(
                self.root,
                names=FixtureNames(
                    repo_name=FIXTURE_REPO,
                    task_name=FIXTURE_TASK,
                    master_name=FIXTURE_TASK,
                    leaf_name=FIXTURE_LEAF,
                ),
            )
        self.repo_id = self.contract.repo_name
        self.leaf_slug = self.contract.leaf_id.lower().replace("_", "-")
        self.sprint_ref = TaskDocumentRef(
            repository=self.repo_id, path=f"{FIXTURE_SPRINT}/task.json"
        )
        self.master_ref = TaskDocumentRef(
            repository=self.repo_id, path=f"{self.contract.task_root.name}/task.json"
        )
        self.leaf_ref = TaskDocumentRef(
            repository=self.repo_id,
            path=f"{self.contract.task_root.name}/{self.leaf_slug}.json",
        )
        self._write_task_documents()
        # Publish every requirement copy before the first launch, so each projection names all
        # twelve packets and the measured size does not move with the order of the starts.
        prepare_task_document_copies(
            self.contract.coordination_root, self.contract.worktree_group, self.leaf_ref
        )
        self._write_settings()
        with patch.dict(checkout_coordination._declared, {"mode": "test"}):
            self.config = load_config(self.settings_path)
        self.recorded = _Recorded()
        self.runtime = _CatalogRuntime()
        # Rule 7's path check runs at the send boundary: on the exact message the host is handed,
        # inside the create call, not on a copy after the start returns.
        self.send_boundary_missing: dict[str, list[str]] = {}
        # Every launch the host was actually given, whether or not its message was clean: a send
        # that happened must have a snapshot, and a seat still held has not had one yet.
        self.sent_launches: set[str] = set()
        self.runtime.observer = self._check_paths_at_send
        for module in (paseo_bridge, paseo_catalog_reader, paseo_launch, paseo_status):
            self._patch(module, "bridge_call", new=self.runtime)
        self._patch(
            role_launch_workspace,
            "_start_leaf_enclosure",
            new=self._leaf_enclosure,
        )
        patcher = patch(
            "agents_remember.cli.role_brief_message.planned_handover_file",
            self.recorded.record,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        bind_worktree_services(build_default_worktree_services())
        self.addCleanup(reset_worktree_services)

    def _check_paths_at_send(self, command: str, payload: dict[str, Any]) -> None:
        """Rule 7's path check on the message the host is given, at the moment it is given."""

        if command != "agent-create":
            return
        message = payload.get("prompt")
        if not isinstance(message, str) or not message:
            return
        _head, heading, projection_part = message.rpartition(f"{HANDOVER_HEADING}\n")
        projection: dict[str, Any] = {}
        if heading:
            decoded, _end = json.JSONDecoder().raw_decode(projection_part)
            projection = decoded
        # The record is keyed by the launch's request id, which every projection of that launch
        # carries, so a held delivery's snapshot — the saved opening plus the waiting work the host
        # is actually given — is the one a later check of the opening will find. A message that
        # carries no projection has no launch, and falls back to its own bytes.
        request_id = projection.get("requestId")
        key = request_id if isinstance(request_id, str) and request_id else _message_key(message)
        self.sent_launches.add(key)
        self.send_boundary_missing[key] = _missing_paths(message, projection)

    def _patch(self, target: Any, name: str, *, new: Any) -> None:
        patcher = (
            patch.object(target, name, new)
            if not isinstance(target, str)
            else patch(target, new=new)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    # The fixture's world.

    def _write_task_documents(self) -> None:
        write_task_doc(
            self.contract.coordination_root / "tasks" / self.repo_id / FIXTURE_SPRINT,
            TaskDocument.model_validate(
                {
                    "id": "SPRINT",
                    "slug": "task",
                    "title": "First message sprint",
                    "kind": "master",
                    "repo": self.repo_id,
                    "createdAt": "2026-10-21T10:00:00+00:00",
                    "orchestrates": [self.contract.task_root.name],
                    # The sprint's own landing line: a step-up records a decision on it.
                    "integrationBranch": "main",
                }
            ),
        )
        write_task_doc(
            self.contract.task_root,
            TaskDocument.model_validate(
                {
                    "id": self.contract.task_id,
                    "slug": "task",
                    "title": self.contract.task_name,
                    "kind": "master",
                    "repo": self.repo_id,
                    "createdAt": "2026-10-21T10:01:00+00:00",
                    "subTasks": [
                        {
                            "number": self.contract.leaf_id,
                            "name": "First message",
                            "file": f"{self.leaf_slug}.md",
                            "status": "inProgress",
                        }
                    ],
                }
            ),
        )
        requirements = self.contract.task_root / "requirements"
        requirements.mkdir(parents=True, exist_ok=True)
        for number in range(1, 13):
            (requirements / _packet_name(number)).write_text(
                f"# MIK-R{number:02d} @ v1\n\nA requirement of the first message.\n",
                encoding="utf-8",
            )
        write_task_doc(
            self.contract.task_root,
            TaskDocument.model_validate(
                {
                    "id": self.contract.leaf_id,
                    "slug": self.leaf_slug,
                    "title": "First message",
                    "kind": "subTask",
                    "status": "inProgress",
                    "repo": self.repo_id,
                    "createdAt": "2026-10-21T10:02:00+00:00",
                    "master": "task.json",
                    # Twelve requirement packets: more than any leaf of this master names, so the
                    # projection measured here is the largest one this role can have (rule 5).
                    "requirements": [
                        f"- [MIK-R{number:03d}@v1](requirements/{_packet_name(number)}) — a "
                        "requirement of the first message."
                        for number in range(1, 13)
                    ],
                    "enclosures": [
                        {
                            "leafId": self.contract.leaf_id,
                            "enclosurePath": self.contract.contract_path.as_posix(),
                        }
                    ],
                }
            ),
        )

    def _write_settings(self) -> None:
        self.settings_path = self.root / "settings" / "ar.json"
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        self.settings_path.write_text(
            json.dumps(
                {
                    "coordinationRoot": self.contract.coordination_root.as_posix(),
                    "workspaceRoot": self.root.as_posix(),
                    "repositories": {self.repo_id: {}},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        # The host this installation launches on (in the MCP authority file), then the user's own
        # settings: a launch choice and a step-up row for every role of ROLE_START_OPERATIONS, and
        # the harness id the product does not ship.
        prepare_host(self.root, self.settings_path, configured=True)
        user_settings = user_settings_path_for_write()
        user_settings.parent.mkdir(parents=True, exist_ok=True)
        current: dict[str, Any] = {}
        current["orchestration"] = {
            "harnesses": {"hermes": {"command": "hermes"}},
            "roles": {
                role: {
                    "harness": HARNESS_IDS[1],
                    "model": ROLE_MODEL,
                    "stepUp": {"model": STEP_UP_MODEL},
                }
                for role in ROLE_START_OPERATIONS
            },
        }
        user_settings.write_text(
            json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def _leaf_enclosure(self, _config: Any, _leaf: Any, *, parent_task: str = ""):
        """The enclosure the fixture's contract already opened for this leaf."""

        del parent_task
        return self.contract.contract_path, {
            "enclosurePreparation": "found",
            "worktree_group": self.contract.worktree_group,
            "code_worktree": self.contract.code_worktree,
            "memory_worktree": self.contract.memory_worktree,
        }

    def refs_of(self, role: str) -> dict[str, Any]:
        """The task references a role's own selection carries, from the code's table."""

        required, accepted, forbidden = PARENTLESS_START_SELECTIONS[canonical_role(role)]
        provided = {
            "sprintDocumentRef": self.sprint_ref,
            "masterDocumentRef": self.master_ref,
            "taskDocumentRef": self.leaf_ref,
        }
        return {
            key: reference
            for (key, reference), wanted in zip(
                provided.items(), (required, accepted, forbidden), strict=True
            )
            if wanted is not False
        }

    def request(self, role: str, harness: str, **extra: Any) -> RoleDispatchRequest:
        return RoleDispatchRequest.model_validate(
            {
                "role": role,
                "requestId": uuid.uuid4(),
                **self.refs_of(role),
                "agentOverride": {"agentId": harness},
                **extra,
            }
        )

    def starter(self, role: str) -> StartingAgent:
        return StartingAgent(
            str(uuid.uuid4()),
            role,
            f"{role} · first message",
            sprint_ref=self.sprint_ref,
            master_ref=self.master_ref,
            task_ref=self.leaf_ref if role in LEAF_ROLES else None,
        )

    def receipt_path(self, request: RoleDispatchRequest) -> Path:
        return role_launch_receipts._receipt_path(
            self.config,
            request,
            request.request_id if request.role in TASKLESS_ROLES else None,
        )

    def receipt(self, request: RoleDispatchRequest) -> dict[str, Any]:
        return json.loads(self.receipt_path(request).read_text(encoding="utf-8"))

    def sent_prompt(self, request: RoleDispatchRequest) -> str:
        """The first message the host was given for this request (MIK-R193 rule 1)."""

        key = f"ar-role-launch:{request.request_id}"
        for command, payload in self.runtime.calls:
            if (
                command == "agent-create"
                and payload.get("idempotencyKey") == key
                and "prompt" in payload
            ):
                return payload["prompt"]
        raise AssertionError(f"no first message was sent for {request.request_id}")

    def release(self, receipt: dict[str, Any]) -> None:
        """Free the seat for the next combination: one seat holds one agent at a time."""

        execution = receipt.get("execution") or {}
        agent = execution.get("agentId")
        if isinstance(agent, str) and agent in self.runtime.agents:
            self.runtime.agents[agent]["archivedAt"] = "2026-10-21T10:30:00.000Z"
        elif receipt.get("status") == "held" and receipt.get("hostAgentExists") is False:
            selection = receipt.get("selection")
            if isinstance(selection, dict):
                path = role_launch_receipts._receipt_path(
                    self.config, RoleSelection.model_validate(selection)
                )
                path.unlink(missing_ok=True)

    def start(self, role: str, harness: str, **extra: Any) -> tuple[Any, dict[str, Any]]:
        request = self.request(role, harness, **extra)
        role_launch_routes._start_execution(self.config, request)
        receipt = self.receipt(request)
        return request, receipt

    # The checks of rules 1, 3, 5, 6 and 7.

    def check_message(  # noqa: PLR0913 - one check list, one call per world
        self,
        message: str,
        receipt: dict[str, Any],
        *,
        role: str,
        harness: str,
        kind: str,
        expect_snapshot: bool = True,
    ) -> None:
        operation = _operation_of(role)
        where = f"{role}/{operation}, {harness}, {kind}"
        body, separator, line = message.rpartition("\n")
        self.assertTrue(separator, f"{where}: the message has no artifact line")
        position, resolved_line, resolved_body = resolve_handover_envelope(
            message, receipt["handoverArtifact"], receipt["handoverFile"]
        )
        self.assertEqual(position, "suffix", f"{where}: the artifact line is not trailing")
        self.assertEqual(
            line, resolved_line, f"{where}: the trailing line differs from the resolved envelope"
        )
        self.assertEqual(
            body, resolved_body, f"{where}: the body differs from the resolved envelope"
        )
        self.assertIn(
            "holds the launch handover above this line",
            line,
            f"{where}: the trailing artifact line omits its direction wording",
        )
        self.assertIn(
            receipt["handoverArtifact"]["path"], line, f"{where}: the line omits the hand-over text"
        )
        self.assertIn(
            receipt["handoverFile"]["path"], line, f"{where}: the line omits the complete hand-over"
        )
        self.assertIn(
            receipt["handoverArtifact"]["sha256"], line, f"{where}: the line omits the text's SHA"
        )
        self.assertIn(
            receipt["handoverFile"]["sha256"],
            line,
            f"{where}: the line omits the complete hand-over's SHA",
        )
        handover = self.recorded.of(receipt)
        stored = receipt["handoverFile"]["content"]
        self.assertEqual(
            json.dumps(handover, ensure_ascii=False, indent=1) + "\n",
            stored,
            f"{where}: the file does not hold the hand-over object's own rendering",
        )
        self.assertEqual(
            json.loads(stored),
            handover,
            f"{where}: the file does not hold the hand-over object",
        )
        self.assertEqual(
            Path(receipt["handoverFile"]["path"]).read_text(encoding="utf-8"),
            stored,
            f"{where}: the written complete hand-over differs from the saved text",
        )
        self.assertEqual(
            Path(receipt["handoverArtifact"]["path"]).read_text(encoding="utf-8"),
            body,
            f"{where}: the hand-over text differs from what precedes the artifact line",
        )
        head, heading, projection_text_part = body.rpartition(f"{HANDOVER_HEADING}\n")
        self.assertTrue(heading, f"{where}: the message has no hand-over heading")
        # The projection is one compact object exactly as the message carries it; a successor or
        # step-up line may follow it.
        projection, end = json.JSONDecoder().raw_decode(projection_text_part)
        self.check_structure(body, projection, where)
        expected = project_handover(
            handover,
            handover_file={
                "path": receipt["handoverFile"]["path"],
                "sha256": receipt["handoverFile"]["sha256"],
            },
            bound_document=self._bound_document(handover),
        )
        self.assertEqual(
            projection_text_part[:end],
            projection_text(expected),
            f"{where}: the message's projection is not the object's compact rendering",
        )
        self.assertEqual(projection, expected, f"{where}: the projection is not the object's")
        self.check_projected_values(projection, handover, receipt, where)
        self.assertNotIn(PROJECTION_FILE_FIELD, projection)
        self.assertLessEqual(set(projection), set(PROJECTION_FIELDS))
        budgets = json.loads(BUDGETS_PATH.read_text(encoding="utf-8"))["handover"]
        key = f"{role}/{operation}"
        entry = budgets.get(key) or budgets["system-specialist"]
        measured = projection_tokens(
            projection_text(projection).replace(self.root.as_posix(), FIXED_ROOT)
        )
        self.assertLessEqual(
            measured,
            entry["budget_tokens"],
            f"{where}: the projection is {measured} tokens, over its "
            f"{entry['budget_tokens']} budget",
        )
        self.check_nothing_twice(message, projection, where)
        self.check_reachable(head, projection, handover, where)
        self.check_paths(message, projection, where, expect_snapshot=expect_snapshot)

    def check_structure(self, body: str, projection: dict[str, Any], where: str) -> None:
        """Verify static-prefix-first layout, Launch Context placement, and recovery dedup."""

        self.assertTrue(
            body.startswith("AR ROLE BRIEF:"),
            f"{where}: the static role brief header does not start the message",
        )
        self.assertEqual(
            body.count(SPLIT_WORK_DIRECTION),
            1,
            f"{where}: the split-work direction does not stand exactly once",
        )
        self.assertLessEqual(
            body.count(f"## {SHARED_BLOCK_HEADING}"),
            1,
            f"{where}: the block's heading stands more than once",
        )
        self.assertEqual(
            body.count(f"{LAUNCH_CONTEXT_HEADING}\n\n"),
            1,
            f"{where}: the Launch Context heading does not stand exactly once",
        )
        at = body.index(SPLIT_WORK_DIRECTION)
        tools = body.index("AR tools:")
        launch_context_at = body.index(f"{LAUNCH_CONTEXT_HEADING}\n\n")
        started_by_at = body.index("Started by: ", launch_context_at)
        first_read_at = body.index(
            "Each contentDigest is launch snapshot;",
            launch_context_at,
        )
        link_roots_at = body.index("Link roots: skill=", launch_context_at)
        handover_at = body.rindex(f"{HANDOVER_HEADING}\n")
        self.assertLess(at, tools, f"{where}: the direction stands after the AR-tools paragraph")
        if f"## {SHARED_BLOCK_HEADING}" in body:
            shared_at = body.index(f"## {SHARED_BLOCK_HEADING}")
            self.assertLess(tools, shared_at, f"{where}: the shared block precedes AR tools")
            self.assertLess(
                shared_at,
                launch_context_at,
                f"{where}: the shared block stands after Launch Context",
            )
        self.assertLess(
            tools, launch_context_at, f"{where}: Launch Context precedes the static prefix"
        )
        self.assertLess(started_by_at, first_read_at, f"{where}: Started by follows first_read")
        self.assertLess(first_read_at, link_roots_at, f"{where}: Link roots precedes first_read")
        self.assertLess(link_roots_at, handover_at, f"{where}: Link roots follows the handover")
        static_prefix = body[:launch_context_at]
        launch_context = body[launch_context_at:handover_at]
        self.assertNotIn(
            "](skill://agents-remember/skills/l-01-agent-lifecycles/",
            static_prefix,
            f"{where}: an uncompacted lifecycle skill URI link remains in the static prefix",
        )
        has_shared_recovery = (
            "refused-write.md" in static_prefix
            and "never keep a blanket ban on writing it by hand" in static_prefix
        )
        has_task_document = bool(projection.get("documents"))
        if has_shared_recovery:
            self.assertNotIn(
                "refused-write.md",
                launch_context,
                f"{where}: Launch Context repeats the refused-write recovery ladder",
            )
            self.assertNotIn(
                "never keep a blanket ban on writing it by hand",
                launch_context,
                f"{where}: Launch Context repeats the manual write recovery sentence",
            )
        elif has_task_document:
            self.assertIn(
                "skills/l-01-agent-lifecycles/reference/refused-write.md",
                launch_context,
                f"{where}: Launch Context dropped the refused-write fallback without shared block",
            )
            self.assertIn(
                "never keep a blanket ban on writing it by hand",
                launch_context,
                f"{where}: Launch Context dropped the manual write fallback without shared block",
            )

    def _bound_document(self, handover: dict[str, Any]) -> dict[str, Any] | None:
        selection = handover["selection"]
        return (
            selection.get("taskDocumentRef")
            or selection.get("masterDocumentRef")
            or selection.get("sprintDocumentRef")
        )

    def check_nothing_twice(self, message: str, projection: dict[str, Any], where: str) -> None:
        repeated = sorted(
            {" ".join(window) for window, count in _passages(message).items() if count > 1}
        )
        self.assertEqual(repeated, [], f"{where}: a passage of 40 words appears twice")
        seen: dict[str, str] = {}
        for key, value in projection.items():
            for text in _long_strings(value):
                if _may_repeat(text):
                    continue
                self.assertNotIn(
                    text, seen, f"{where}: {key} repeats a long value of {seen.get(text)}"
                )
                seen[text] = key
        # MIK-R196 rule 4: only the admitted Bootstrap role/operation pair may hold one value.
        compared = {
            key: value
            for key, value in projection.items()
            if (projection.get("role"), projection.get("operation")) != ("bootstrap", "bootstrap")
            or key != "operation"
        }
        frozen = [json.dumps(value, sort_keys=True) for value in compared.values()]
        self.assertEqual(len(frozen), len(set(frozen)), f"{where}: two fields hold one value")

    def check_projected_values(
        self,
        projection: dict[str, Any],
        handover: dict[str, Any],
        receipt: dict[str, Any],
        where: str,
    ) -> None:
        """Every projected field derives losslessly from the full hand-over object."""

        self.assertNotIn(
            PROJECTION_FILE_FIELD,
            projection,
            f"{where}: duplicate inline handoverFile leaked into the projection",
        )
        self.assertEqual(
            receipt["handoverFile"]["path"],
            Path(handover["taskReportPath"]).with_suffix(".handover.json").as_posix(),
            f"{where}: receipt handoverFile path does not match report path",
        )
        rendered = (
            projection["documents"][0].get("renderedReadPath")
            if projection.get("documents")
            else None
        )
        for key, value in projection.items():
            self.assertIn(key, handover, f"{where}: {key} is no field of the hand-over object")
            self._check_projected_field(key, value, handover, rendered, where)
        for omitted in FILE_ONLY_FIELDS:
            self.assertNotIn(
                omitted,
                projection,
                f"{where}: file-only field {omitted!r} leaked into the projection",
            )
        for omitted_nested in FILE_ONLY_NESTED:
            found, _nested = _lookup(projection, omitted_nested)
            self.assertFalse(
                found,
                f"{where}: file-only nested field {omitted_nested!r} leaked into the projection",
            )

    def _check_projected_field(
        self,
        key: str,
        value: Any,
        handover: dict[str, Any],
        rendered: str | None,
        where: str,
    ) -> None:
        if key == "selection":
            self.assertEqual(
                value,
                {k: v for k, v in handover["selection"].items() if v is not None},
                f"{where}: projected selection does not match non-null selection",
            )
        elif key == "documents":
            self._check_projected_document(value, handover, where)
        elif key == "taskDocumentFiles":
            self._check_projected_task_document_files(value, handover, rendered, where)
        elif key == "workspace":
            self.assertLessEqual(set(value), set(WORKSPACE_FIELDS))
            for nested, nested_value in value.items():
                self.assertEqual(
                    nested_value, handover["workspace"][nested], f"{where}: workspace.{nested}"
                )
        elif key == "arMcpContext":
            self._check_projected_ar_mcp_context(value, handover["arMcpContext"], where)
        elif key == "host":
            self._check_projected_host(value, handover, where)
        elif key == "leafSeats":
            self.assertEqual(
                value,
                {"roles": handover["leafSeats"]["roles"]},
                f"{where}: projected leafSeats should carry roles only",
            )
            self.assertIn("roleMessageArguments", handover["leafSeats"])
        else:
            self.assertEqual(value, handover[key], f"{where}: {key} is not the object's value")

    def _check_projected_document(self, value: Any, handover: dict[str, Any], where: str) -> None:
        self.assertEqual(len(value), 1, f"{where}: the projection names {len(value)} documents")
        bound = self._bound_document(handover)
        source = next(
            (doc for doc in handover["documents"] if doc.get("taskDocumentRef") == bound),
            handover["documents"][-1],
        )
        identity = source.get("documentIdentity") or {}
        read_args = source.get("taskDocReadArgs") or {}
        expected = {
            k: v
            for k, v in {
                "id": identity.get("id"),
                "kind": identity.get("kind"),
                "repo_id": read_args.get("repo_id"),
                "task_name": read_args.get("task_name"),
                "slug": read_args.get("slug"),
                "renderedReadPath": source.get("renderedReadPath"),
                "jsonPath": read_args.get("json_path"),
                "contentDigest": source.get("contentDigest"),
            }.items()
            if v is not None
        }
        selected_ref = handover["selection"].get("taskDocumentRef") or bound
        if (
            source.get("taskDocumentRef") is not None
            and source.get("taskDocumentRef") != selected_ref
        ):
            expected["taskDocumentRef"] = source["taskDocumentRef"]
        self.assertEqual(value[0], expected, f"{where}: projected document mismatch")

    def _check_projected_task_document_files(
        self,
        value: dict[str, Any],
        handover: dict[str, Any],
        rendered: str | None,
        where: str,
    ) -> None:
        self.assertTrue(value, f"{where}: empty taskDocumentFiles should be omitted")
        raw = handover["taskDocumentFiles"]
        if "paths" in value:
            self.assertEqual(value["paths"], raw["paths"], f"{where}: taskDocumentFiles.paths")
            self.assertNotEqual(value["paths"], [rendered], f"{where}: redundant paths kept")
        if "extraCopies" in value:
            expected_extra = [copy for copy in raw["copies"] if copy != rendered]
            self.assertEqual(value["extraCopies"], expected_extra, f"{where}: extraCopies")
            self.assertTrue(value["extraCopies"], f"{where}: empty extraCopies")
        if "missingCopies" in value:
            self.assertEqual(
                value["missingCopies"], raw["missingCopies"], f"{where}: missingCopies"
            )
            self.assertTrue(value["missingCopies"], f"{where}: empty missingCopies")
        if "state" in value:
            self.assertEqual(value["state"], raw["state"], f"{where}: taskDocumentFiles.state")
            self.assertNotEqual(value["state"], "inside-working-folder")

    def _check_projected_ar_mcp_context(
        self, value: dict[str, Any], raw: dict[str, Any], where: str
    ) -> None:
        reader_args = raw.get("readerArguments")
        if isinstance(reader_args, dict):
            if (
                set(reader_args) == {"context_packet", "read_ar_files"}
                and reader_args["context_packet"] == reader_args["read_ar_files"]
            ):
                expected = {"readerArguments": {"shared": reader_args["context_packet"]}}
            else:
                expected = {"readerArguments": reader_args}
        else:
            expected = {
                k: raw[k]
                for k in ("availableRepositoryIds", "repositorySelection")
                if raw.get(k) is not None
            }
        self.assertEqual(value, expected, f"{where}: projected arMcpContext mismatch")

    def _check_projected_host(
        self, value: dict[str, Any], handover: dict[str, Any], where: str
    ) -> None:
        raw_host = handover["host"]
        selection = handover["selection"]
        self.assertEqual(
            value["developerQuestionRoute"],
            raw_host["developerQuestionRoute"],
            f"{where}: host.developerQuestionRoute mismatch",
        )
        raw_parent = raw_host.get("parent")
        if raw_parent is None:
            self.assertNotIn("parent", value, f"{where}: unexpected host.parent")
            return
        projected_parent = value["parent"]
        for field in ("agentId", "role", "task"):
            self.assertEqual(projected_parent.get(field), raw_parent.get(field))
        for ref_key in ("sprintDocumentRef", "masterDocumentRef", "taskDocumentRef"):
            raw_ref = raw_parent.get(ref_key)
            if raw_ref is None or raw_ref == selection.get(ref_key):
                self.assertNotIn(ref_key, projected_parent, f"{where}: redundant parent.{ref_key}")
            else:
                self.assertEqual(projected_parent.get(ref_key), raw_ref)
        raw_return = raw_parent.get("returnAddress")
        if isinstance(raw_return, dict):
            projected_return = projected_parent["returnAddress"]
            self.assertEqual(projected_return.get("role"), raw_return.get("role"))
            for addr_key, sel_key in (
                ("sprint_document_ref", "sprintDocumentRef"),
                ("master_document_ref", "masterDocumentRef"),
                ("task_document_ref", "taskDocumentRef"),
            ):
                raw_addr_ref = raw_return.get(addr_key)
                if raw_addr_ref is None or raw_addr_ref == selection.get(sel_key):
                    self.assertNotIn(addr_key, projected_return)
                else:
                    self.assertEqual(projected_return.get(addr_key), raw_addr_ref)

    def check_reachable(
        self,
        opening: str,
        projection: dict[str, Any],
        handover: dict[str, Any],
        where: str,
    ) -> None:
        self.assertEqual(
            _unreachable(opening, projection, handover),
            [],
            f"{where}: the brief names a value that is in neither the projection nor the file",
        )
        for name in sorted(_code_names(opening)):
            head = name.split(".", 1)[0].split("[", 1)[0]
            if head not in set(handover) | {PROJECTION_FILE_FIELD}:
                continue
            if _lookup(projection, name)[0]:
                continue
            self.assertIn(
                "trailing `AR handover artifacts:` line",
                opening,
                f"{where}: the message does not say where {name!r} stands",
            )

    def check_paths(
        self,
        message: str,
        projection: dict[str, Any],
        where: str,
        *,
        expect_snapshot: bool = True,
    ) -> None:
        """Every absolute path the message emits is there, but the ones the role writes.

        ``expect_snapshot`` is false only for a seat whose start was held and whose delivery this
        world has not performed: nothing was sent, so there is no send to verify yet. Every launch
        that reached the host must carry a snapshot, and a missing one is a failure rather than a
        clean read.
        """

        self.assertEqual(
            _missing_paths(message, projection),
            [],
            f"{where}: the message names a path that is not there",
        )
        # The same check ran on the message the host was handed, at the moment it was handed, and
        # the snapshot it recorded is the one for this launch. A launch with no snapshot is a
        # failed check, not a clean one: the send itself is the thing being verified, and a held
        # delivery's snapshot is keyed by the same request id as the opening that is checked here.
        key = projection.get("requestId")
        if not (isinstance(key, str) and key):
            key = _message_key(message)
        if expect_snapshot or key in self.sent_launches:
            self.assertIn(
                key,
                self.send_boundary_missing,
                f"{where}: no send-boundary snapshot exists for this launch, so its send was "
                "never checked",
            )
        if key in self.send_boundary_missing:
            self.assertEqual(
                self.send_boundary_missing[key],
                [],
                f"{where}: the send-boundary check found a path that is not there",
            )
