from __future__ import annotations

import hashlib
import json
import stat
import unittest
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agents_remember.application.role_launch_context import (
    RoleLaunchContext,
    parentless_selection_violation,
    resolve_role_launch_context,
    selection_binding,
)
from agents_remember.application.skill_resources.provider import shipped_composition_corpus
from agents_remember.cli import (
    role_launch_admission,
    role_launch_liveness,
    role_launch_preparation,
    role_launch_receipts,
    role_launch_routes,
    role_launch_workspace,
    role_start_execution,
)
from agents_remember.cli.paseo_bridge import (
    BRIDGE_REFUSED,
    RUNTIME_NOT_CONFIGURED,
    PaseoBridgeFailure,
)
from agents_remember.cli.paseo_role_start import _set_selections
from agents_remember.cli.role_handover_file import planned_handover_file
from agents_remember.cli.role_launch_preparation import (
    ROLE_START_OPERATIONS,
)
from agents_remember.cli.role_launch_receipts import _bind_task_report_access
from agents_remember.kernel.primitives.paseo_host_contract import PASEO_VERSION
from agents_remember.kernel.primitives.paseo_runtime_settings import parse_paseo_runtime_settings
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.role_agents import RoleStartSetCall
from agents_remember.models.role_capsules.manifest import parse_composition_manifest
from agents_remember.models.role_launcher import (
    LauncherRole,
    RoleDispatchRequest,
    RoleLauncherOptionsRequest,
    RoleSelection,
)
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks.document import TaskDocument
from agents_remember.tasks.store import write_task_doc
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from paseo_runtime_test_support import write_runtime_block


def _runtime_config(root: Path) -> McpRuntimeConfig:
    settings = parse_paseo_runtime_settings(
        {
            "installPrefix": (root / "paseo" / "prefix").as_posix(),
            "home": (root / "paseo" / "home").as_posix(),
            "listen": "127.0.0.1:6835",
            "version": PASEO_VERSION,
            "providers": {},
            "embed": [],
        }
    )
    config_path = root / "settings" / "ar.json"
    write_runtime_block(config_path, settings)
    return McpRuntimeConfig(
        config_path=config_path,
        coordination_root=root / "coordination",
        workspace_root=root / "projects",
        transcript_root=root / "coordination" / "logs" / "mcp",
    )


class TaskReportAccessTests(unittest.TestCase):
    def test_report_link_writes_to_canonical_task_reports(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / "leaf-enclosure"
            workspace.mkdir()
            task_reports = root / "task" / "notes" / "reports"
            task_reports.mkdir(parents=True)

            access = _bind_task_report_access(workspace, task_reports)
            report = access / "role-launch" / "worker-report.md"
            report.parent.mkdir()
            report.write_text("native worker report\n", encoding="utf-8")

            self.assertTrue(access.is_symlink())
            self.assertEqual(report.resolve().parent, task_reports / "role-launch")
            self.assertEqual(
                (task_reports / "role-launch" / "worker-report.md").read_text(encoding="utf-8"),
                "native worker report\n",
            )
            self.assertEqual(_bind_task_report_access(workspace, task_reports), access)

            access.unlink()
            access.mkdir()
            with self.assertRaisesRegex(ValueError, "non-link"):
                _bind_task_report_access(workspace, task_reports)


class MessageBindingProjectionTests(unittest.TestCase):
    def test_projection_reuses_identical_request_content_and_refuses_replacement(self) -> None:
        with TemporaryDirectory() as temporary:
            config = _runtime_config(Path(temporary))
            request_id = uuid.uuid4()
            binding = {
                "requestId": str(request_id),
                "role": "worker",
                "operation": "implementation",
                "selection": {"taskDocumentRef": {"repository": "repo", "path": "task/leaf.json"}},
                "taskDocumentDigest": "task-digest",
                "taskReportPath": "/coordination/task/notes/reports/worker.md",
                "capsuleDigest": "capsule-digest",
            }
            reference = role_launch_receipts._message_binding_projection_reference(
                config, request_id, binding
            )
            created = role_launch_receipts._place_message_binding_projection(
                config, request_id, binding, reference
            )
            path = Path(reference["path"])
            exact_bytes = path.read_bytes()

            self.assertIs(created, True)
            self.assertEqual(json.loads(exact_bytes), binding)
            self.assertEqual(hashlib.sha256(exact_bytes).hexdigest(), reference["sha256"])
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertIs(
                role_launch_receipts._place_message_binding_projection(
                    config, request_id, binding, reference
                ),
                False,
            )
            self.assertEqual(path.read_bytes(), exact_bytes)
            role_launch_receipts._verify_message_binding_projection(
                config, request_id, binding, reference
            )

            changed_binding = {**binding, "taskReportPath": "/other/request.md"}
            changed_reference = role_launch_receipts._message_binding_projection_reference(
                config, request_id, changed_binding
            )
            with self.assertRaisesRegex(ValueError, "different immutable message-binding"):
                role_launch_receipts._place_message_binding_projection(
                    config, request_id, changed_binding, changed_reference
                )
            with self.assertRaisesRegex(ValueError, "different message content"):
                role_launch_receipts._verify_message_binding_projection(
                    config, request_id, changed_binding, reference
                )
            self.assertEqual(path.read_bytes(), exact_bytes)

    def test_launch_receipt_references_projection_before_native_launch(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = _runtime_config(root)
            request_id = uuid.uuid4()
            request = RoleDispatchRequest(role="architect", requestId=request_id)
            context = RoleLaunchContext(
                role="architect", sprint=None, master=None, task=None, effective_task=None
            )
            selection = selection_binding(request)
            binding = {
                "requestId": str(request_id),
                "role": "architect",
                "operation": "planning",
                "selection": selection,
                "taskDocumentDigest": "task-document-digest",
                "taskReportPath": (root / "report.md").as_posix(),
                "capsuleDigest": "capsule-digest",
            }
            reference = role_launch_receipts._message_binding_projection_reference(
                config, request_id, binding
            )
            # The complete hand-over the real builder returns with its message: its reference and
            # the text that file holds, planned by the product's own planner.
            handover = {"schema": "ar-role-handover/v1", "requestId": str(request_id)}
            handover_file, handover_file_content = planned_handover_file(
                (root / "report.md").as_posix(), handover
            )
            prepared = {
                "prompt": "prepared prompt",
                "capsuleOperation": "planning",
                "capsuleDigest": "capsule-digest",
                "taskDocumentDigest": "task-document-digest",
                "taskReportPath": (root / "report.md").as_posix(),
                "canonicalTaskReportPath": (root / "report.md").as_posix(),
                "handoverFile": handover_file,
                "handoverFileContent": handover_file_content,
                "messageBindingProjection": {
                    "requestId": str(request_id),
                    "binding": binding,
                    **reference,
                },
            }
            receipt_path = role_launch_receipts._receipt_path(config, request, request_id)
            workspace = {"path": root.as_posix()}

            def execute(
                _config: McpRuntimeConfig,
                path: Path,
                receipt: dict[str, object],
            ) -> JSONResponse:
                projection_path = Path(reference["path"])
                self.assertEqual(json.loads(projection_path.read_text(encoding="utf-8")), binding)
                self.assertEqual(
                    receipt["messageBindingProjection"],
                    reference,
                )
                stored_receipt = role_launch_receipts._read_receipt(path)
                assert stored_receipt is not None
                self.assertEqual(stored_receipt["messageBindingProjection"], reference)
                return JSONResponse({"status": "running"})

            def dispatch() -> JSONResponse:
                with (
                    patch.object(
                        role_launch_routes, "resolve_role_launch_context", return_value=context
                    ),
                    patch.object(
                        role_start_execution, "resolve_role_launch_context", return_value=context
                    ),
                    patch.object(
                        role_start_execution, "_request_digest", return_value="request-digest"
                    ),
                    patch.object(role_launch_routes, "_migrate_taskless_legacy_receipt"),
                    patch.object(role_start_execution, "_migrate_taskless_legacy_receipt"),
                    patch.object(
                        role_launch_preparation, "_resolve_workspace", return_value=workspace
                    ),
                    patch.object(
                        role_launch_preparation,
                        "_role_defaults",
                        return_value=(
                            {"agent": "codex", "model": None, "effort": None},
                            ("codex",),
                        ),
                    ),
                    patch.object(
                        role_launch_preparation,
                        "resolve_agent_selection",
                        return_value=("codex", {"model": "gpt-5.6-luna"}),
                    ),
                    patch.object(
                        role_launch_preparation, "_compile_handover", return_value=prepared
                    ),
                    patch.object(
                        role_launch_routes, "provider_accepts_tool_servers", return_value=True
                    ),
                    patch.object(role_launch_routes, "_receipt_path", return_value=receipt_path),
                    patch.object(role_launch_admission, "_receipt_path", return_value=receipt_path),
                    patch.object(role_start_execution, "_receipt_path", return_value=receipt_path),
                    patch.object(
                        role_launch_routes, "_execute_prepared_launch", side_effect=execute
                    ),
                ):
                    return role_launch_routes._role_launch_dispatch_endpoint(config, request)

            response = dispatch()

            self.assertEqual(response.status_code, 200)
            exact_bytes = Path(reference["path"]).read_bytes()
            changed_binding = {**binding, "taskReportPath": "/other/request.md"}
            changed_reference = role_launch_receipts._message_binding_projection_reference(
                config, request_id, changed_binding
            )
            prepared["messageBindingProjection"] = {
                "requestId": str(request_id),
                "binding": changed_binding,
                **changed_reference,
            }
            # The write-once rule is reached by a request that has its binding file but no
            # receipt, as an attempt leaves it that ended before its receipt. A request with a
            # receipt is answered from that receipt and is not compiled again.
            receipt_path.unlink()
            with self.assertRaises(HTTPException) as raised:
                dispatch()
            self.assertEqual(raised.exception.status_code, 409)
            self.assertIn("different immutable message-binding", str(raised.exception.detail))
            self.assertEqual(Path(reference["path"]).read_bytes(), exact_bytes)
            self.assertFalse(receipt_path.exists())


class RoleExecutionResultTests(unittest.TestCase):
    def test_manual_role_operations_are_admitted_by_the_shipped_manifest(self) -> None:
        with shipped_composition_corpus() as (root, manifest):
            parsed = parse_composition_manifest((root / manifest).read_bytes())

        self.assertEqual(
            set(ROLE_START_OPERATIONS),
            {
                "architect",
                "investigator",
                "orchestrator",
                "manager",
                "worker",
                "reviewer",
                "curator",
                "consolidator",
                # The free agent the dashboard's launcher admits.
                "bootstrap",
            },
        )
        expected_altitudes = {
            "architect": "sprint",
            "investigator": "sprint",
            "orchestrator": "sprint",
            "manager": "master",
            "worker": "leaf",
            "reviewer": "leaf",
            "curator": "leaf",
            "consolidator": "leaf",
            "bootstrap": "free-agent",
        }
        self.assertEqual(
            {role: parsed.roles[role].altitude for role in ROLE_START_OPERATIONS},
            expected_altitudes,
        )
        self.assertTrue(
            {
                "worktree_start",
                "worktree_status",
                "worktree_sync",
                "worktree_closeout_apply",
                "worktree_closeout_preview",
            }
            <= set(parsed.roles["architect"].tools)
        )
        for role, operation in ROLE_START_OPERATIONS.items():
            with self.subTest(role=role, operation=operation):
                self.assertIn(operation, parsed.roles[role].operations)
                self.assertIn(role, parsed.operations[operation].applies_to_roles)

    def test_public_execution_retains_the_selected_capsule_operation(self) -> None:
        public = role_launch_receipts._public_execution(
            {
                "requestId": str(uuid.uuid4()),
                "role": "worker",
                "status": "starting",
                "capsuleOperation": "implementation",
            }
        )

        self.assertEqual(public["capsuleOperation"], "implementation")

    def test_taskless_can_start_means_fresh_request_while_bound_live_seat_remains_singleton(
        self,
    ) -> None:
        for status in ("running", "stopped", "completed", "failed", "rejected", "interrupted"):
            with self.subTest(role="architect", status=status):
                self.assertTrue(
                    role_launch_receipts._public_execution({"role": "architect", "status": status})[
                        "canStart"
                    ]
                )
        for status in ("starting", "unknown"):
            with self.subTest(role="investigator", status=status):
                self.assertFalse(
                    role_launch_receipts._public_execution(
                        {"role": "investigator", "status": status}
                    )["canStart"]
                )
        self.assertFalse(
            role_launch_receipts._public_execution({"role": "worker", "status": "running"})[
                "canStart"
            ]
        )

    def test_public_execution_whitelists_the_host_fields_and_keeps_the_saved_call_private(
        self,
    ) -> None:
        host = {
            "kind": "paseo-agent",
            "serverId": "srv_owned",
            "workspaceId": "wks_owned",
            "agentId": "8a6f0d3e-5f55-4c0b-9d53-6f0f1f6f2a10",
        }
        public = role_launch_receipts._public_execution(
            {
                "role": "worker",
                "status": "unknown",
                "agentId": host["agentId"],
                "hostAgentExists": True,
                "pendingArchiveAgentId": "an-older-agent",
                "execution": {**host, "internalHandle": "must-not-escape"},
                "replayRequest": {"agent": {"agentId": host["agentId"], "prompt": "first message"}},
            }
        )

        self.assertEqual(public["execution"], host)
        self.assertEqual(
            set(public),
            {
                "role",
                "status",
                "execution",
                "canStart",
                "canRetry",
                "canRevive",
                # Rule 9: a leaf seat names the agent that holds it.
                "holderAgentId",
            },
        )
        self.assertEqual(public["holderAgentId"], host["agentId"])
        # Retry needs the saved call: without it there is nothing to repeat.
        self.assertEqual((public["canStart"], public["canRetry"]), (False, True))
        for status in ("starting", "unknown"):
            without_call = role_launch_receipts._public_execution(
                {"role": "worker", "status": status}
            )
            self.assertEqual((without_call["canStart"], without_call["canRetry"]), (False, False))

    def test_report_availability_is_projected_independently_of_session_status(self) -> None:
        with TemporaryDirectory() as temporary:
            report = Path(temporary) / "task-report.md"
            receipt = {
                "status": "running",
                "report": {"path": str(report), "canonicalPath": str(report)},
            }
            self.assertFalse(role_launch_receipts._public_execution(receipt)["report"]["available"])
            report.write_text("bounded report\n", encoding="utf-8")
            public = role_launch_receipts._public_execution(receipt)
            self.assertEqual(public["status"], "running")
            self.assertTrue(public["report"]["available"])


class RoleProjectDispatchTests(unittest.TestCase):
    def test_projects_architect_dispatch_remains_available(self) -> None:
        # A fresh root every run: a stale old-location settings file under a reused
        # root trips the settings-location upgrade refusal before dispatch runs.
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(
                role_launch_routes,
                "_start_execution",
                return_value=JSONResponse({"status": "running"}),
            ) as start:
                response = role_launch_routes._role_launch_dispatch_endpoint(
                    _runtime_config(root),
                    RoleDispatchRequest(role="architect", requestId=uuid.uuid4()),
                )
            self.assertEqual(response.status_code, 200)
            start.assert_called_once()


class TasklessExecutionIdentityTests(unittest.TestCase):
    def test_request_address_is_exact_for_taskless_revive_and_unchanged_for_bound_revive(
        self,
    ) -> None:
        taskless_id = uuid.uuid4()
        taskless = RoleDispatchRequest(role="architect", requestId=taskless_id, action="revive")
        taskless_receipt = {
            "requestId": str(taskless_id),
            "selection": selection_binding(taskless),
        }
        self.assertTrue(role_launch_receipts._receipt_address_matches(taskless_receipt, taskless))
        self.assertFalse(
            role_launch_receipts._receipt_address_matches(
                taskless_receipt,
                RoleDispatchRequest(role="architect", requestId=uuid.uuid4(), action="revive"),
            )
        )

        bound = RoleDispatchRequest(
            role="worker",
            requestId=uuid.uuid4(),
            action="revive",
            sprintDocumentRef=TaskDocumentRef(repository="repo", path="sprint.json"),
            masterDocumentRef=TaskDocumentRef(repository="repo", path="master.json"),
            taskDocumentRef=TaskDocumentRef(repository="repo", path="master/leaf.json"),
        )
        bound_receipt = {
            "requestId": str(uuid.uuid4()),
            "selection": selection_binding(bound),
        }
        self.assertTrue(role_launch_receipts._receipt_address_matches(bound_receipt, bound))

    def test_same_request_replays_but_second_intent_gets_a_distinct_receipt_and_report(
        self,
    ) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = _runtime_config(root)
            config.coordination_root.mkdir(exist_ok=True)
            first_id = uuid.uuid4()
            second_id = uuid.uuid4()
            first = RoleDispatchRequest(role="architect", requestId=first_id)
            second = RoleDispatchRequest(role="architect", requestId=second_id)

            first_path = role_launch_receipts._receipt_path(config, first, first_id)
            self.assertEqual(
                first_path, role_launch_receipts._receipt_path(config, first, first_id)
            )
            self.assertNotEqual(
                first_path, role_launch_receipts._receipt_path(config, second, second_id)
            )
            workspace = {
                "path": (root / "projects").as_posix(),
                # The report path is resolved under the access root (L71); a
                # taskless role reports beside its own access folder.
                "taskReportAccessRoot": (root / "role-reports" / "architect").as_posix(),
            }
            context = RoleLaunchContext(
                role="architect", sprint=None, master=None, task=None, effective_task=None
            )
            first_report = role_launch_preparation._role_report_path(
                context, workspace, request_id=first_id
            )
            second_report = role_launch_preparation._role_report_path(
                context, workspace, request_id=second_id
            )
            self.assertNotEqual(first_report, second_report)

            receipt = {
                "schema": "ar-role-execution/v1",
                "requestId": str(first_id),
                "role": "architect",
                "selection": selection_binding(first),
                "requestDigest": "same-payload",
                "status": "unknown",
                "agentId": "owned-agent",
                "replayRequest": {
                    "workspace": {"cwd": workspace["path"]},
                    "agent": {"agentId": "owned-agent", "prompt": "saved"},
                },
            }
            self.assertTrue(role_launch_receipts._create_receipt(first_path, receipt))
            with patch.object(
                role_launch_liveness,
                "_execute_prepared_launch",
                return_value=JSONResponse({"status": "running"}),
            ) as replay:
                same_request = role_launch_liveness._reconcile_prior_execution(
                    config, first_path, first, "same-payload"
                )
                second_intent = role_launch_liveness._reconcile_prior_execution(
                    config,
                    role_launch_receipts._receipt_path(config, second, second_id),
                    second,
                    "same-payload",
                )

            self.assertIsNotNone(same_request)
            self.assertEqual(replay.call_count, 1)
            self.assertEqual(
                replay.call_args.args[2]["replayRequest"]["agent"]["agentId"], "owned-agent"
            )
            self.assertIsNone(second_intent)

    def test_one_time_migration_moves_only_matching_taskless_history_ids(self) -> None:
        with TemporaryDirectory() as temporary:
            config = _runtime_config(Path(temporary))
            config.coordination_root.mkdir(exist_ok=True)
            current_id, archived_id, foreign_id = (uuid.uuid4() for _ in range(3))
            selection = RoleDispatchRequest(role="architect", requestId=current_id)
            legacy = role_launch_receipts._legacy_receipt_path(config, selection)
            history = legacy.parent / "history"

            def receipt(request_id: uuid.UUID, role: str = "architect", selection_binding=None):
                return {
                    "schema": "ar-role-execution/v1",
                    "requestId": str(request_id),
                    "role": role,
                    "selection": selection_binding
                    or {
                        "role": role,
                        "sprintDocumentRef": None,
                        "masterDocumentRef": None,
                        "taskDocumentRef": None,
                    },
                    "status": "running",
                    "createdAt": str(request_id),
                }

            self.assertTrue(role_launch_receipts._create_receipt(legacy, receipt(current_id)))
            self.assertTrue(
                role_launch_receipts._create_receipt(
                    history / f"{archived_id}.json", receipt(archived_id)
                )
            )
            unrelated = receipt(
                foreign_id,
                selection_binding={
                    "role": "architect",
                    "sprintDocumentRef": {"repository": "other", "path": "master.json"},
                    "masterDocumentRef": None,
                    "taskDocumentRef": None,
                },
            )
            self.assertTrue(
                role_launch_receipts._create_receipt(history / f"{foreign_id}.json", unrelated)
            )
            system_id = uuid.uuid4()
            self.assertTrue(
                role_launch_receipts._create_receipt(
                    history / f"{system_id}.json",
                    receipt(system_id, role="investigator"),
                )
            )

            options = RoleLauncherOptionsRequest(role="architect")
            with patch.object(role_launch_routes, "_launcher_catalog", return_value={}):
                response = role_launch_routes._role_launch_options_endpoint(config, options)

            self.assertEqual(response.status_code, 200)
            rows = json.loads(bytes(response.body))["executions"]
            self.assertEqual(
                {row["requestId"] for row in rows}, {str(current_id), str(archived_id)}
            )
            self.assertFalse(legacy.exists())
            self.assertFalse((history / f"{archived_id}.json").exists())
            self.assertTrue((history / f"{foreign_id}.json").is_file())
            self.assertTrue((history / f"{system_id}.json").is_file())


def _write_task_tree(tasks: Path) -> None:
    """A standalone master, a sprint-commanded master, and a sprint that commands neither."""

    def write_master(
        folder: str,
        document_id: str,
        *,
        orchestrates: tuple[str, ...] | None = None,
        leaves: tuple[str, ...] = (),
    ) -> None:
        write_task_doc(
            tasks / folder,
            TaskDocument.model_validate(
                {
                    "id": document_id,
                    "slug": "task",
                    "title": document_id,
                    "kind": "master",
                    "repo": "repo",
                    "createdAt": "2026-11-12T00:00:00+00:00",
                    **(
                        {"orchestrates": list(orchestrates)}
                        if orchestrates is not None
                        else {"executionNature": "atomic"}
                    ),
                    "subTasks": [
                        {
                            "number": leaf,
                            "name": leaf,
                            "file": f"{leaf}.md",
                            "status": "inProgress",
                        }
                        for leaf in leaves
                    ],
                }
            ),
        )

    def write_leaf(folder: str, leaf: str) -> None:
        write_task_doc(
            tasks / folder,
            TaskDocument.model_validate(
                {
                    "id": leaf,
                    "slug": leaf,
                    "title": leaf,
                    "kind": "subTask",
                    "repo": "repo",
                    "createdAt": "2026-11-12T00:01:00+00:00",
                    "status": "inProgress",
                    "master": "task.json",
                }
            ),
        )

    write_leaf("lonely", "01_leaf")
    write_master("lonely", "LONELY", leaves=("01_leaf",))
    write_leaf("commanded", "01_leaf")
    write_master("commanded", "COMMANDED", leaves=("01_leaf",))
    write_master("sprint", "SPRINT", orchestrates=("commanded",))
    write_master("other", "OTHER", orchestrates=("elsewhere",))


class StandaloneMasterSelectionTests(unittest.TestCase):
    """A master that no sprint commands is a selection every role that may work it can name."""

    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = _runtime_config(Path(temporary.name))
        self.repo = "repo"
        _write_task_tree(self.config.coordination_root / "tasks" / self.repo)
        self.lonely = TaskDocumentRef(repository=self.repo, path="lonely/task.json")
        self.lonely_leaf = TaskDocumentRef(repository=self.repo, path="lonely/01_leaf.json")
        self.commanded = TaskDocumentRef(repository=self.repo, path="commanded/task.json")
        self.commanded_leaf = TaskDocumentRef(repository=self.repo, path="commanded/01_leaf.json")
        self.sprint = TaskDocumentRef(repository=self.repo, path="sprint/task.json")
        self.other_sprint = TaskDocumentRef(repository=self.repo, path="other/task.json")

    def resolve(self, role: LauncherRole, **references: TaskDocumentRef) -> RoleLaunchContext:
        return resolve_role_launch_context(self.config, RoleSelection(role=role, **references))

    def assert_effective(self, context: RoleLaunchContext, ref: TaskDocumentRef) -> None:
        effective = context.effective_task
        assert effective is not None
        self.assertEqual(effective.ref, ref)

    def test_a_manager_resolves_a_standalone_master_with_no_sprint(self) -> None:
        context = self.resolve("manager", masterDocumentRef=self.lonely)
        self.assertIsNone(context.sprint)
        master = context.master
        assert master is not None
        self.assertEqual(master.ref, self.lonely)
        self.assert_effective(context, self.lonely)

    def test_the_leaf_roles_resolve_a_leaf_of_a_standalone_master(self) -> None:
        roles: tuple[LauncherRole, ...] = ("worker", "reviewer", "curator", "consolidator")
        for role in roles:
            with self.subTest(role=role):
                context = self.resolve(
                    role, masterDocumentRef=self.lonely, taskDocumentRef=self.lonely_leaf
                )
                self.assertIsNone(context.sprint)
                self.assert_effective(context, self.lonely_leaf)

    def test_the_set_selections_admit_a_leaf_of_a_standalone_master(self) -> None:
        """role_start_set's three seats resolve on a master that no sprint commands."""

        call = RoleStartSetCall(
            request_id=uuid.uuid4(),
            master_document_ref=self.lonely,
            task_document_ref=self.lonely_leaf,
        )
        selections = _set_selections(self.config, call)
        self.assertEqual(
            [selection.role for selection in selections], ["worker", "reviewer", "curator"]
        )
        for selection in selections:
            with self.subTest(role=selection.role):
                context = resolve_role_launch_context(self.config, selection)
                self.assertIsNone(context.sprint)
                self.assert_effective(context, self.lonely_leaf)

    def test_an_investigator_resolves_a_standalone_master(self) -> None:
        context = self.resolve("investigator", masterDocumentRef=self.lonely)
        self.assertIsNone(context.sprint)
        master = context.master
        assert master is not None
        self.assertEqual(master.ref, self.lonely)
        self.assert_effective(context, self.lonely)

    def test_a_sprint_given_for_a_standalone_master_is_refused_as_its_own(self) -> None:
        with self.assertRaisesRegex(ValueError, "stands on its own"):
            self.resolve(
                "manager", sprintDocumentRef=self.other_sprint, masterDocumentRef=self.lonely
            )

    def test_a_commanded_master_still_requires_its_sprint(self) -> None:
        with self.assertRaisesRegex(ValueError, "is commanded by sprint repo/sprint/task.json"):
            self.resolve("manager", masterDocumentRef=self.commanded)

    def test_a_foreign_sprint_is_still_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "not commanded by the selected sprint"):
            self.resolve(
                "manager",
                sprintDocumentRef=self.other_sprint,
                masterDocumentRef=self.commanded,
            )

    def test_a_master_under_its_own_sprint_starts_as_before(self) -> None:
        context = self.resolve(
            "worker",
            sprintDocumentRef=self.sprint,
            masterDocumentRef=self.commanded,
            taskDocumentRef=self.commanded_leaf,
        )
        sprint = context.sprint
        assert sprint is not None
        self.assertEqual(sprint.ref, self.sprint)
        self.assert_effective(context, self.commanded_leaf)

    def test_the_parentless_table_admits_a_master_without_a_sprint(self) -> None:
        self.assertIsNone(parentless_selection_violation("manager", None, self.lonely, None))
        self.assertIsNone(
            parentless_selection_violation("worker", None, self.lonely, self.lonely_leaf)
        )
        self.assertIsNone(parentless_selection_violation("investigator", None, self.lonely, None))
        self.assertIn(
            "requires a canonical master selection",
            parentless_selection_violation("worker", None, None, self.lonely_leaf) or "",
        )
        self.assertIsNone(parentless_selection_violation("investigator", None, None, None))

    def test_a_leaf_return_address_names_the_standalone_master_alone(self) -> None:
        context = self.resolve(
            "worker", masterDocumentRef=self.lonely, taskDocumentRef=self.lonely_leaf
        )
        self.assertEqual(
            role_launch_preparation._return_address(None, context),
            {
                "role": "manager",
                "master_document_ref": {"repository": self.repo, "path": "lonely/task.json"},
            },
        )

    def test_a_standalone_masters_leaf_records_the_master_as_its_outer_task(self) -> None:
        context = self.resolve(
            "worker", masterDocumentRef=self.lonely, taskDocumentRef=self.lonely_leaf
        )
        self.assertEqual(role_launch_workspace._recorded_parent(context), "lonely")

    def test_a_commanded_masters_leaf_still_records_the_sprint(self) -> None:
        context = self.resolve(
            "worker",
            sprintDocumentRef=self.sprint,
            masterDocumentRef=self.commanded,
            taskDocumentRef=self.commanded_leaf,
        )
        self.assertEqual(role_launch_workspace._recorded_parent(context), "sprint")


class BootstrapColdLauncherTests(unittest.TestCase):
    """The launcher installs the host first, then serves Bootstrap's real choices."""

    def cold_config(self, root: Path) -> McpRuntimeConfig:
        return McpRuntimeConfig(
            config_path=root / "settings" / "ar.json",
            coordination_root=root / "coordination",
            workspace_root=root / "projects",
            transcript_root=root / "logs",
        )

    @staticmethod
    def host_options() -> dict[str, object]:
        return {
            "roleDefaults": {
                "available": True,
                "role": "bootstrap",
                "agent": "hermes",
                "model": "hermes-large",
                "effort": "high",
                "mode": "default",
            },
            "agents": [
                {
                    "id": "hermes",
                    "label": "Hermes",
                    "models": [
                        {
                            "id": "hermes-large",
                            "label": "Hermes Large",
                            "efforts": [{"id": "high", "label": "High"}],
                        }
                    ],
                    "modes": [{"id": "default", "label": "Default"}],
                }
            ],
            "catalogDiscovery": {"source": "fresh", "readAt": "2026-11-30T17:00:00Z"},
            "catalogOrigin": "paseo:installed",
        }

    def test_a_hostless_launcher_installs_the_host_then_reads_real_options(self) -> None:
        with TemporaryDirectory() as temporary:
            config = self.cold_config(Path(temporary))
            missing = PaseoBridgeFailure(RUNTIME_NOT_CONFIGURED, "no Paseo runtime configured")
            with (
                patch.object(
                    role_launch_routes,
                    "_launcher_catalog",
                    side_effect=[missing, self.host_options()],
                ),
                patch.object(
                    role_launch_routes,
                    "provision_bootstrap_host",
                    return_value={"stages": [{"stage": "host", "state": "provisioned"}]},
                ) as provision,
            ):
                response = role_launch_routes._role_launch_options_endpoint(
                    config, RoleLauncherOptionsRequest(role="bootstrap")
                )

            self.assertTrue(provision.called)
            self.assertEqual(response.status_code, 200)
            body = json.loads(bytes(response.body))
            self.assertTrue(body["coldStart"])
            self.assertEqual([agent["id"] for agent in body["agents"]], ["hermes"])
            self.assertEqual(body["roleDefaults"]["model"], "hermes-large")
            self.assertEqual(body["agents"][0]["models"][0]["id"], "hermes-large")
            self.assertNotIn("host-default", json.dumps(body))
            self.assertIn("installed and started", body["coldStartDetail"])

    def test_a_real_bridge_failure_is_not_turned_into_a_cold_install(self) -> None:
        with TemporaryDirectory() as temporary:
            config = self.cold_config(Path(temporary))
            refused = PaseoBridgeFailure(BRIDGE_REFUSED, "the runtime refused the catalog")
            with (
                patch.object(role_launch_routes, "_launcher_catalog", side_effect=refused),
                patch.object(role_launch_routes, "provision_bootstrap_host") as provision,
                self.assertRaises(HTTPException) as raised,
            ):
                role_launch_routes._role_launch_options_endpoint(
                    config, RoleLauncherOptionsRequest(role="bootstrap")
                )

            self.assertEqual(raised.exception.status_code, 502)
            self.assertIn("the runtime refused the catalog", str(raised.exception.detail))
            self.assertFalse(provision.called)

    def test_a_block_present_soft_catalog_installs_the_host_then_reads_choices(self) -> None:
        with TemporaryDirectory() as temporary:
            config = self.cold_config(Path(temporary))
            soft = {
                "roleDefaults": {"available": False, "role": "bootstrap"},
                "agents": [],
                "catalogDiscovery": {
                    "source": "unknown",
                    "readAt": None,
                    "error": "Neither the product Node nor the host exists; run runtime_install",
                },
                "catalogOrigin": "paseo:uninstalled",
            }
            with (
                patch.object(
                    role_launch_routes,
                    "_launcher_catalog",
                    side_effect=[soft, self.host_options()],
                ),
                patch.object(
                    role_launch_routes,
                    "provision_bootstrap_host",
                    return_value={"stages": [{"stage": "host", "state": "provisioned"}]},
                ) as provision,
            ):
                response = role_launch_routes._role_launch_options_endpoint(
                    config, RoleLauncherOptionsRequest(role="bootstrap")
                )

            self.assertTrue(provision.called)
            body = json.loads(bytes(response.body))
            self.assertTrue(body["coldStart"])
            self.assertEqual(body["roleDefaults"]["agent"], "hermes")
            self.assertEqual(body["agents"][0]["models"][0]["id"], "hermes-large")

    def test_a_selected_cold_payload_reaches_the_start(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = self.cold_config(root)
            request = RoleDispatchRequest(
                role="bootstrap",
                requestId=uuid.uuid4(),
                agentOverride={
                    "agentId": "hermes",
                    "modelId": "hermes-large",
                    "effortId": "high",
                    "modeId": "default",
                },
            )
            seen: list[RoleDispatchRequest] = []
            with (
                patch.object(
                    role_launch_routes,
                    "admit",
                    return_value=type("Admission", (), {"existing": False})(),
                ),
                patch.object(role_launch_routes, "prepare_first_run_for"),
                patch.object(
                    role_launch_routes, "with_caller_harness", side_effect=lambda _c, r: r
                ),
                patch.object(
                    role_launch_routes,
                    "_start_execution",
                    side_effect=lambda _c, r, _s: seen.append(r) or JSONResponse({"ok": True}),
                ),
            ):
                role_launch_routes._role_launch_dispatch_endpoint(config, request)

            assert seen[0].agent_override is not None
            self.assertEqual(seen[0].agent_override.agent_id, "hermes")
            self.assertEqual(seen[0].agent_override.model_id, "hermes-large")
            self.assertEqual(seen[0].agent_override.effort_id, "high")
            self.assertEqual(seen[0].agent_override.mode_id, "default")

    def test_another_role_still_refuses_a_missing_host(self) -> None:
        with TemporaryDirectory() as temporary:
            config = self.cold_config(Path(temporary))
            with self.assertRaises(HTTPException) as raised:
                role_launch_routes._role_launch_options_endpoint(
                    config, RoleLauncherOptionsRequest(role="architect")
                )

            self.assertEqual(raised.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
