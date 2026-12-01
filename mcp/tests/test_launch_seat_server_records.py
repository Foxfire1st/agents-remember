"""L51-R1 and L51-R2 under one tool server per seat: the records a launch confirmation rests on.

A seat server is detached from its harness, so its binding record is ``detached`` and its parent
is not the harness. It writes that record before the forwarder writes its own, which carries the
same binding with the harness as its parent. A launch confirms on the forwarder's record, with or
without harness roots and without ``/proc``; a detached record neither confirms a seat nor counts
against one. A retried launch names its new seat in the forwarder's ``--seat`` argument.
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
import uuid
from typing import Any

from agents_remember.application.agent_binding import (
    AGENT_ID_VARIABLE,
    REQUEST_ID_VARIABLE,
    TOOL_SERVER_NAME,
)
from agents_remember.cli import role_launch_confirmation
from agents_remember.cli.role_launch_confirmation import confirm_seat_binding
from agents_remember.serving import server_bindings
from agents_remember.serving.server_bindings import ProcessAncestor
from test_launch_identity_confirmation import (
    _LaunchFixture,
    _write_binding_file,
    _write_fake_proc,
)

_FORWARDER_CMDLINE = b"python\x00-I\x00-S\x00/pkg/agents_remember/mcp/seat/forwarder.py"


def _live_pids(case: unittest.TestCase, count: int) -> list[int]:
    """Processes that live for the case: a binding record is read only while its process lives.

    Each record of a case gets a process of its own, so a confirmation that rests on the wrong
    record names the wrong process.
    """

    pids = []
    for _ in range(count):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
        case.addCleanup(child.wait)
        case.addCleanup(child.kill)
        pids.append(child.pid)
    return pids


class TestSeatServerRecords(_LaunchFixture):
    """What a detached record may and may not do, with and without harness roots and ``/proc``."""

    def test_retry_launch_call_rewrites_seat_flag_in_both_forms(self) -> None:
        old_id, new_id = str(uuid.uuid4()), str(uuid.uuid4())
        for raw_args, expected_args in (
            (
                ["-I", "-S", "/pkg/forwarder.py", "--seat", old_id, "--config", "/tmp/s.json"],
                ["-I", "-S", "/pkg/forwarder.py", "--seat", new_id, "--config", "/tmp/s.json"],
            ),
            (
                ["-I", "-S", "/pkg/forwarder.py", f"--seat={old_id}", "--config", "/tmp/s.json"],
                ["-I", "-S", "/pkg/forwarder.py", f"--seat={new_id}", "--config", "/tmp/s.json"],
            ),
        ):
            call: dict[str, Any] = {
                "agent": {
                    "agentId": old_id,
                    "idempotencyKey": "ar-role-launch:req",
                    "mcpServers": {
                        TOOL_SERVER_NAME: {
                            "type": "stdio",
                            "command": "/usr/bin/python3",
                            "args": list(raw_args),
                            "env": {AGENT_ID_VARIABLE: old_id, REQUEST_ID_VARIABLE: "req"},
                        }
                    },
                }
            }
            retried = role_launch_confirmation._retry_launch_call(call, new_id)
            self.assertEqual(retried["agent"]["agentId"], new_id)
            self.assertEqual(
                retried["agent"]["mcpServers"][TOOL_SERVER_NAME]["env"][AGENT_ID_VARIABLE], new_id
            )
            self.assertEqual(
                retried["agent"]["mcpServers"][TOOL_SERVER_NAME]["args"], expected_args
            )
            self.assertEqual(call["agent"]["mcpServers"][TOOL_SERVER_NAME]["args"], raw_args)

    def test_under_roots_detached_records_neither_confirm_nor_count_against_the_seat(
        self,
    ) -> None:
        proc_root = self.root / "fake-proc"
        self.replace(server_bindings, "PROC_ROOT", proc_root)
        seat_id, req_id, foreign_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        server_pid, forwarder_pid, other_server_pid, other_forwarder_pid = _live_pids(self, 4)
        hpid, hstart = 43001, "harness-start"
        seat_env = f"PASEO_AGENT_ID={seat_id}\x00".encode()
        _write_fake_proc(
            proc_root,
            {
                hpid: (1, hstart, seat_env, b"codex"),
                forwarder_pid: (hpid, "fwd-start", seat_env, _FORWARDER_CMDLINE),
            },
        )
        self.assertEqual(
            server_bindings.harness_root_pids(seat_id),
            [ProcessAncestor(pid=hpid, processStart=hstart)],
        )
        # The harness reaps orphans (a subreaper), so the detached seat servers lie under it too.
        under = {
            "parent_pid": hpid,
            "parent_start": hstart,
            "ancestors": [ProcessAncestor(pid=hpid, processStart=hstart)],
        }

        # The seat server's detached record under the root, alone: the seat waits for its forwarder.
        _write_binding_file(
            self.config,
            "a-seat-server.json",
            pid=server_pid,
            proc_start="srv-start",
            agent_id=seat_id,
            request_id=req_id,
            detached=True,
            **under,
        )
        alone = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertFalse(alone.confirmed)
        self.assertEqual(alone.reason, "binding-not-registered")
        self.assertEqual(alone.harness_root_pids, (hpid,))

        # Beside it, another seat's detached server under the same root: still waiting, no refusal.
        _write_binding_file(
            self.config,
            "a-other-seat-server.json",
            pid=other_server_pid,
            proc_start="other-srv-start",
            agent_id=foreign_id,
            request_id=str(uuid.uuid4()),
            detached=True,
            **under,
        )
        beside = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertFalse(beside.confirmed)
        self.assertEqual(beside.reason, "binding-not-registered")

        # The forwarder's record under the root confirms the seat on the forwarder.
        own_path = _write_binding_file(
            self.config,
            "b-forwarder.json",
            pid=forwarder_pid,
            proc_start="fwd-start",
            agent_id=seat_id,
            request_id=req_id,
            **under,
        )
        confirmed = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertTrue(confirmed.confirmed and confirmed.ancestry_checked)
        self.assertEqual(confirmed.server_pid, forwarder_pid)
        self.assertEqual(confirmed.harness_root_pids, (hpid,))

        # Another seat's forwarder under the same harness refuses the seat.
        foreign_path = _write_binding_file(
            self.config,
            "c-other-forwarder.json",
            pid=other_forwarder_pid,
            proc_start="other-fwd-start",
            agent_id=foreign_id,
            request_id=str(uuid.uuid4()),
            **under,
        )
        multi = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertFalse(multi.confirmed)
        self.assertEqual(multi.reason, "multiple-bound-servers")
        self.assertEqual(multi.foreign_agent_ids, (foreign_id,))

        own_path.unlink()
        foreign_only = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertFalse(foreign_only.confirmed)
        self.assertEqual(foreign_only.reason, "foreign-binding")

        # An unreadable forwarder under the same harness refuses the seat.
        foreign_path.unlink()
        _write_binding_file(
            self.config,
            "c-unreadable-forwarder.json",
            pid=other_forwarder_pid,
            proc_start="other-fwd-start",
            binding_state="unreadable",
            unreadable_reason="bad AR_ROLE",
            **under,
        )
        unreadable = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertFalse(unreadable.confirmed)
        self.assertEqual(unreadable.reason, "unreadable-binding")
        self.assertIn("bad AR_ROLE", unreadable.detail or "")

    def test_without_roots_the_seat_waits_for_its_forwarder_and_checks_the_forwarders_parent(
        self,
    ) -> None:
        proc_root = self.root / "fake-proc"
        self.replace(server_bindings, "PROC_ROOT", proc_root)
        seat_id, req_id, foreign_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        server_pid, forwarder_pid, other_server_pid, other_forwarder_pid = _live_pids(self, 4)
        _write_fake_proc(proc_root, {os.getpid(): (55555, "self-start", b"", b"python")})
        harness = {"parent_pid": 55555, "parent_start": "harness-start"}
        subreaper = {"parent_pid": 456, "parent_start": "subreaper-start"}
        self.assertEqual(server_bindings.harness_root_pids(seat_id), [])

        # Two seats' detached servers under one systemd --user subreaper: the seat waits, and
        # sharing that parent refuses nothing.
        _write_binding_file(
            self.config,
            "a-other-seat-server.json",
            pid=other_server_pid,
            proc_start="other-srv-start",
            agent_id=foreign_id,
            request_id=str(uuid.uuid4()),
            detached=True,
            **subreaper,
        )
        _write_binding_file(
            self.config,
            "a-seat-server.json",
            pid=server_pid,
            proc_start="srv-start",
            agent_id=seat_id,
            request_id=req_id,
            detached=True,
            **subreaper,
        )
        waiting = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertFalse(waiting.confirmed)
        self.assertEqual(waiting.reason, "binding-not-registered")
        self.assertEqual(waiting.ancestry_skipped_reason, "harness-root-not-found")

        # The forwarder's record confirms the seat on the forwarder, sorted after the seat
        # server's. Another seat's server detached under the harness itself is no sibling.
        _write_binding_file(
            self.config,
            "b-forwarder.json",
            pid=forwarder_pid,
            proc_start="fwd-start",
            agent_id=seat_id,
            request_id=req_id,
            **harness,
        )
        _write_binding_file(
            self.config,
            "b-other-seat-server.json",
            pid=other_server_pid,
            proc_start="other-srv-start",
            agent_id=foreign_id,
            request_id=str(uuid.uuid4()),
            detached=True,
            **harness,
        )
        confirmed = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertTrue(confirmed.confirmed)
        self.assertEqual(confirmed.server_pid, forwarder_pid)
        self.assertEqual(confirmed.ancestry_skipped_reason, "harness-root-not-found")

        # Another seat's forwarder under the same parent refuses the seat.
        _write_binding_file(
            self.config,
            "c-other-forwarder.json",
            pid=other_forwarder_pid,
            proc_start="other-fwd-start",
            agent_id=foreign_id,
            request_id=str(uuid.uuid4()),
            **harness,
        )
        collision = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertFalse(collision.confirmed)
        self.assertEqual(collision.reason, "multiple-bound-servers")
        self.assertEqual(collision.foreign_agent_ids, (foreign_id,))

    def test_without_proc_the_seat_waits_for_its_forwarder_and_confirms_on_it(self) -> None:
        self.replace(server_bindings, "PROC_ROOT", self.root / "no-such-proc")
        seat_id, req_id = str(uuid.uuid4()), str(uuid.uuid4())
        server_pid, forwarder_pid = _live_pids(self, 2)
        _write_binding_file(
            self.config,
            "a-seat-server.json",
            pid=server_pid,
            proc_start=None,
            parent_pid=1,
            agent_id=seat_id,
            request_id=req_id,
            detached=True,
        )
        waiting = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertFalse(waiting.confirmed)
        self.assertEqual(waiting.reason, "binding-not-registered")
        self.assertEqual(waiting.ancestry_skipped_reason, "proc-unavailable")

        _write_binding_file(
            self.config,
            "b-forwarder.json",
            pid=forwarder_pid,
            proc_start=None,
            parent_pid=9999,
            agent_id=seat_id,
            request_id=req_id,
        )
        confirmed = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertTrue(confirmed.confirmed)
        self.assertIs(confirmed.ancestry_checked, False)
        self.assertEqual(confirmed.server_pid, forwarder_pid)
        self.assertEqual(confirmed.ancestry_skipped_reason, "proc-unavailable")
