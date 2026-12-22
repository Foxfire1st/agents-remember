"""The negative controls of the first-message checks themselves (MIK-R193 rules 1, 6, 7).

Each case fails the check under test when the check is blind: a duplicate the projection keeps,
a name nothing holds, a path cut at a space, and a held delivery whose snapshot is missing. The
world and the checks are in :mod:`role_first_message_support`.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from agents_remember.application.role_launch_context import LEAF_ROLES
from agents_remember.cli import role_held_messages, role_launch_routes
from agents_remember.cli.role_handover_projection import (
    PROJECTION_FILE_FIELD,
    project_handover,
)
from agents_remember.cli.role_held_messages import HeldMessage
from role_first_message_support import (
    FIXTURE_HARNESSES,
    FirstMessageMatrixBase,
    _message_key,
    _missing_paths,
    _projection_of,
    _unreachable,
)


class FirstMessageMatrixTests(FirstMessageMatrixBase):
    def test_the_repeat_check_exempts_only_the_bootstrap_pair(self) -> None:
        """B21: only the admitted Bootstrap role/operation pair may hold one value twice."""
        pair = {"role": "bootstrap", "operation": "bootstrap"}
        self.check_nothing_twice("", pair, "the admitted pair")
        controls = (pair | {"task": "bootstrap"}, {"role": "worker", "operation": "worker"})
        for control in controls:
            self.assertRaises(AssertionError, self.check_nothing_twice, "", control, "control")

    def test_the_reachability_check_refuses_a_name_that_is_nowhere(self) -> None:
        """Rule 7's oracle answers for a file-only root, an index and a name that is nowhere.

        A check that only recognised projected roots would pass a brief naming a field nothing
        holds; these controls fail that check and pass the two the rule allows.
        """

        request, receipt = self.start("worker", FIXTURE_HARNESSES[0])
        handover = self.recorded.of(receipt)
        message = self.sent_prompt(request)
        _head, _heading, projection_part = message.rpartition(
            "AR owner assignment and canonical task handover:\n"
        )
        projection, _end = json.JSONDecoder().raw_decode(projection_part)
        self.release(receipt)
        # A name that no field of the hand-over object starts: not a hand-over reference at all.
        self.assertEqual(_unreachable("`role_start` and `stop`", projection, handover), [])
        # Fields of the file the projection leaves out: reachable through the file.
        for file_only in (
            "contextPacket",
            "assignment",
            "canonicalTaskReportPath",
            "host.ownerRelation",
            "host.developerQuestions",
        ):
            self.assertEqual(_unreachable(f"`{file_only}`", projection, handover), [])
        # Indexed paths through documents[0]: projected fields and file-only fields are reachable.
        self.assertEqual(_unreachable("`documents[0].renderedReadPath`", projection, handover), [])
        self.assertEqual(_unreachable("`documents[0].taskDocReadArgs`", projection, handover), [])
        # A file-only root with a part the object does not have, and a projected root likewise.
        for name in (
            "capsule.missing",
            "contextPacket.missing",
            "workspace.missing",
            "host.missing",
        ):
            self.assertEqual(
                _unreachable(f"see `{name}`", projection, handover),
                [name],
                f"{name}: the reachability check did not report a name that is nowhere",
            )

    def test_the_path_check_reads_a_whitespace_path_whole_and_runs_at_send(self) -> None:
        """B07: a path holding a space is checked as written, and the check runs at the send.

        The negative control the Reviewer reproduced: a message says to read a backticked path
        whose *prefix* exists on disk and whose complete text does not. A check that stops at the
        space accepts it; this one reports the whole path. The second control shows the same check
        running on the message handed to the host, not on a copy read back afterwards.
        """

        folder = self.root / "whitespace"
        folder.mkdir(parents=True, exist_ok=True)
        prefix = folder / "report"
        prefix.write_text("a real file at the prefix only\n", encoding="utf-8")
        complete = f"{prefix} long name.md"
        self.assertTrue(Path(str(prefix)).exists())
        self.assertFalse(Path(complete).exists())
        message = f"Read `{complete}` before you answer.\n"
        self.assertEqual(
            _missing_paths(message, {}),
            [complete],
            "the path check cut a whitespace path at the space and accepted its prefix",
        )
        # The same message, handed to the host: the check records it at the send boundary.
        self._check_paths_at_send("agent-create", {"prompt": message})
        self.assertEqual(
            self.send_boundary_missing.get(_message_key(message)),
            [complete],
            "the path check did not run on the message the host was handed",
        )
        # And a launch with no snapshot at all is refused rather than read as clean.
        with self.assertRaises(AssertionError):
            self.check_paths("no such launch\n", {"requestId": "no-such-request"}, "control")

        # A held delivery is sent as the saved opening plus the waiting work. The check of the
        # opening must find the snapshot of that actual send — so a required path missing from
        # the work, or from the opening, is a failure of the delivery and not a clean read.
        request = self.request("worker", FIXTURE_HARNESSES[0])
        role_launch_routes._start_execution(self.config, request, held=True)
        receipt = self.receipt(request)
        opening = receipt["heldOpeningPrompt"]
        missing_task = str(self.root / "no-such-task-document.json")
        sent = f"{opening}\nReport your role, operation and first read.\nRead `{missing_task}` before you answer.\n"
        self._check_paths_at_send("agent-create", {"prompt": sent})
        projection = _projection_of(opening)
        self.assertIn(projection["requestId"], self.send_boundary_missing)
        with self.assertRaises(AssertionError):
            self.check_paths(opening, projection, "held delivery control")
        # The clean delivery of the same opening passes, which keeps the control negative.
        self._check_paths_at_send(
            "agent-create",
            {"prompt": f"{opening}\nReport your role, operation and first read.\nGo.\n"},
        )
        self.check_paths(opening, projection, "held delivery positive control")
        self.release(self.receipt(request))

    def test_a_held_seat_opens_through_the_delivery_path(self) -> None:
        """Rule 7's held-opening cells drive the real opener, not a stored string.

        For every leaf role and harness the seat is started held, one message is taken into its
        store, and the delivery path opens it. What the host receives is the saved opening plus
        the waiting work, so the opening itself is what rules 1, 3, 5, 6 and 7 are checked on,
        and rule 6's duplicate check covers that opening alone, as it does for any first message.
        """

        built = 0
        for role in sorted(LEAF_ROLES):
            for harness in FIXTURE_HARNESSES:
                with self.subTest(role=role, harness=harness):
                    where = f"{role}, {harness}, held delivery"
                    request = self.request(role, harness)
                    creates_before = sum(
                        1 for command, _payload in self.runtime.calls if command == "agent-create"
                    )
                    role_launch_routes._start_execution(self.config, request, held=True)
                    receipt_path = self.receipt_path(request)
                    receipt = self.receipt(request)
                    self.assertIs(receipt.get("heldSeat"), True)
                    self.assertIs(receipt.get("hostAgentExists"), False)
                    self.assertEqual(receipt.get("execution"), {})
                    creates_after_hold = sum(
                        1 for command, _payload in self.runtime.calls if command == "agent-create"
                    )
                    self.assertEqual(creates_after_hold, creates_before)
                    self.assertNotIn(receipt["agentId"], self.runtime.agents)
                    role_held_messages.hold_message(
                        receipt["workspace"]["path"],
                        receipt["agentId"],
                        HeldMessage(
                            sender_line="From manager · fixture · agent sender-fixture",
                            sender_agent_id="sender-fixture",
                            text="Report your role, operation and first read.",
                            reason="not-running",
                        ),
                    )
                    outcome = role_held_messages.drain_held(self.config, receipt_path, receipt)
                    self.assertEqual(outcome["outcome"], "opened", f"{where}: {outcome}")
                    # A held start reserves the seat without creating a host agent; opening
                    # creates the host agent with the saved opening and waiting work.
                    opened = [
                        call[1]["prompt"]
                        for call in self.runtime.calls
                        if call[0] == "agent-create" and "prompt" in call[1]
                    ][-1]
                    opening = receipt["heldOpeningPrompt"]
                    self.assertTrue(
                        opened.startswith(f"{opening}\n\n"),
                        f"{where}: the delivered turn does not begin with the saved opening",
                    )
                    self.assertEqual(
                        opened.count("Report your role, operation and first read."),
                        1,
                        f"{where}: the waiting work does not stand once in the delivered turn",
                    )
                    self.check_message(
                        opening,
                        self.receipt(request),
                        role=role,
                        harness=harness,
                        kind="held delivery",
                    )
                    self.release(self.receipt(request))
                    built += 1
        self.assertEqual(built, len(LEAF_ROLES) * len(FIXTURE_HARNESSES))

    def test_projection_deduplication_and_opt_in_handover_file_edge_cases(self) -> None:
        """Unit checks for slim projection deduplication branches and opt-in handoverFile."""

        sprint_ref = {"repository": "repo", "path": "sprint/task.json"}
        master_ref = {"repository": "repo", "path": "master/task.json"}
        leaf_ref = {"repository": "repo", "path": "master/leaf.json"}
        other_ref = {"repository": "repo", "path": "other/leaf.json"}
        rendered = "/work/task-documents/master/leaf.md"
        base: dict[str, object] = {
            "schema": "ar-role-handover/v1",
            "selection": {
                "role": "worker",
                "sprintDocumentRef": None,
                "masterDocumentRef": master_ref,
                "taskDocumentRef": leaf_ref,
            },
            "documents": [
                {
                    "taskDocumentRef": leaf_ref,
                    "canonicalTaskPath": "repo/master/leaf.json",
                    "renderedReadPath": rendered,
                    "taskDocReadArgs": {
                        "repo_id": "repo",
                        "task_name": "master",
                        "slug": "leaf",
                        "json_path": "/coord/master/leaf.json",
                        "rendered_path": "/coord/master/leaf.md",
                    },
                    "documentIdentity": {
                        "id": "L1",
                        "slug": "leaf",
                        "kind": "subTask",
                        "title": "Leaf title",
                        "repositoryId": "repo",
                    },
                    "contentDigest": "a" * 64,
                }
            ],
            "taskDocumentFiles": {
                "paths": [rendered],
                "state": "inside-working-folder",
                "copies": [rendered],
                "missingCopies": [],
            },
            "workspace": {
                "path": "/work",
                "codeRoot": "/work/code",
                "memoryRoot": "/work/memory",
                "taskReportRoot": "/coord/notes/reports",
                "taskReportAccessRoot": "/work/role-reports",
                "contractPath": "/coord/contract.md",
            },
            "arMcpContext": {
                "readerArguments": {
                    "context_packet": {"repo_id": "repo"},
                    "read_ar_files": {"repo_id": "repo"},
                }
            },
            "host": {
                "developerQuestionRoute": {"mode": "parent", "agentId": "mgr-1"},
                "parent": {
                    "agentId": "mgr-1",
                    "role": "manager",
                    "task": "MASTER",
                    "sprintDocumentRef": sprint_ref,
                    "masterDocumentRef": master_ref,
                    "taskDocumentRef": None,
                    "returnAddress": {
                        "role": "manager",
                        "sprint_document_ref": sprint_ref,
                        "master_document_ref": master_ref,
                    },
                },
            },
            "leafSeats": {
                "roles": ["worker", "reviewer", "curator"],
                "roleMessageArguments": {"reviewer": {"role": "reviewer"}},
            },
        }
        hf = {"path": "/work/report.handover.json", "sha256": "b" * 64}

        slim = project_handover(base, handover_file=hf, bound_document=leaf_ref)
        self.assertNotIn(PROJECTION_FILE_FIELD, slim)
        self.assertNotIn("sprintDocumentRef", slim["selection"])
        self.assertNotIn("taskDocumentRef", slim["documents"][0])
        self.assertNotIn("taskDocumentFiles", slim)
        self.assertEqual(slim["arMcpContext"], {"readerArguments": {"shared": {"repo_id": "repo"}}})
        self.assertEqual(
            slim["host"]["parent"],
            {
                "agentId": "mgr-1",
                "role": "manager",
                "task": "MASTER",
                "sprintDocumentRef": sprint_ref,
                "returnAddress": {"role": "manager", "sprint_document_ref": sprint_ref},
            },
        )
        self.assertEqual(slim["leafSeats"], {"roles": ["worker", "reviewer", "curator"]})

        # Opt-in handoverFile when explicitly requested and non-None.
        with_file = project_handover(
            base, handover_file=hf, bound_document=leaf_ref, omit_handover_file_field=False
        )
        self.assertEqual(with_file[PROJECTION_FILE_FIELD], hf)
        without_file = project_handover(
            base, handover_file=None, bound_document=leaf_ref, omit_handover_file_field=False
        )
        self.assertNotIn(PROJECTION_FILE_FIELD, without_file)

        # Distinct readerArguments stay per-tool; distinct document ref stays on documents[0].
        divergent = {
            **base,
            "documents": [{**base["documents"][0], "taskDocumentRef": other_ref}],  # type: ignore[index]
            "arMcpContext": {
                "readerArguments": {
                    "context_packet": {"repo_id": "repo"},
                    "read_ar_files": {"repo_id": "repo", "extra": True},
                }
            },
        }
        projected_divergent = project_handover(
            divergent, handover_file=hf, bound_document=other_ref
        )
        self.assertEqual(projected_divergent["documents"][0]["taskDocumentRef"], other_ref)
        self.assertEqual(
            projected_divergent["arMcpContext"]["readerArguments"],
            {
                "context_packet": {"repo_id": "repo"},
                "read_ar_files": {"repo_id": "repo", "extra": True},
            },
        )


if __name__ == "__main__":
    unittest.main()
