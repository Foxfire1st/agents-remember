"""L51-R1 and L51-R2 under one tool server per seat: the records a launch confirmation rests on.

A seat server is detached from its harness, so its binding record is ``detached`` and its parent
is not the harness. It writes that record before the forwarder writes its own, which carries the
same binding with the harness as its parent. A launch confirms on the forwarder's record, with or
without harness roots and without ``/proc``; a detached record neither confirms a seat nor counts
against one. A retried launch names its new seat in the forwarder's ``--seat`` argument.
"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import unittest
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import patch

from agents_remember.application.agent_binding import (
    AGENT_ID_VARIABLE,
    REQUEST_ID_VARIABLE,
    TOOL_SERVER_NAME,
)
from agents_remember.cli import role_launch_confirmation
from agents_remember.cli.role_launch_confirmation import (
    confirm_seat_binding,
    execute_confirmed_launch,
)
from agents_remember.models.host.port import SeatCreationContext
from agents_remember.models.role_launch import LaunchExecutionPolicy, LaunchOutcome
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


class TestExternalSpawnerConfirmation(_LaunchFixture):
    """L80-R2: harness-agnostic external-spawner confirmation, uniqueness, precedence, and deferral."""

    def test_external_spawner_confirms_single_and_two_concurrent_seats_under_shared_daemon(
        self,
    ) -> None:
        proc_root = self.root / "fake-proc"
        self.replace(server_bindings, "PROC_ROOT", proc_root)
        seat1, req1 = str(uuid.uuid4()), str(uuid.uuid4())
        seat2, req2 = str(uuid.uuid4()), str(uuid.uuid4())
        fwd1, fwd2, detached_srv = _live_pids(self, 3)
        gw_pid, gw_start = 60100, "gw-start"
        viewer1, viewer2 = 60101, 60102
        _write_fake_proc(
            proc_root,
            {
                gw_pid: (1, gw_start, b"PATH=/usr/bin\x00", b"external-daemon"),
                viewer1: (1, "v1-start", f"PASEO_AGENT_ID={seat1}\x00".encode(), b"acp-viewer"),
                viewer2: (1, "v2-start", f"PASEO_AGENT_ID={seat2}\x00".encode(), b"acp-viewer"),
                fwd1: (gw_pid, "f1-start", b"", _FORWARDER_CMDLINE),
                fwd2: (gw_pid, "f2-start", b"", _FORWARDER_CMDLINE),
            },
        )
        gw_anc = [ProcessAncestor(pid=gw_pid, processStart=gw_start)]

        # A detached seat server alone never confirms via the external-spawner path (INV-BT54AJ).
        _write_binding_file(
            self.config,
            "detached-seat1.json",
            pid=detached_srv,
            proc_start="det-start",
            parent_pid=gw_pid,
            parent_start=gw_start,
            ancestors=gw_anc,
            agent_id=seat1,
            request_id=req1,
            detached=True,
        )
        waiting = confirm_seat_binding(self.config, seat1, req1)
        self.assertFalse(waiting.confirmed)
        self.assertEqual(waiting.reason, "binding-not-registered")

        # Attached forwarders for two concurrent seats under the same seat-neutral daemon confirm.
        _write_binding_file(
            self.config,
            "fwd1.json",
            pid=fwd1,
            proc_start="f1-start",
            parent_pid=gw_pid,
            parent_start=gw_start,
            ancestors=gw_anc,
            agent_id=seat1,
            request_id=req1,
        )
        _write_binding_file(
            self.config,
            "fwd2.json",
            pid=fwd2,
            proc_start="f2-start",
            parent_pid=gw_pid,
            parent_start=gw_start,
            ancestors=gw_anc,
            agent_id=seat2,
            request_id=req2,
        )
        with patch.object(role_launch_confirmation.time, "sleep") as sleep_mock:
            res1 = confirm_seat_binding(self.config, seat1, req1)
            res2 = confirm_seat_binding(self.config, seat2, req2)
        sleep_mock.assert_not_called()
        for res, expected_pid, expected_viewer in (
            (res1, fwd1, viewer1),
            (res2, fwd2, viewer2),
        ):
            self.assertTrue(res.confirmed)
            self.assertIs(res.ancestry_checked, False)
            self.assertEqual(res.ancestry_skipped_reason, "external-mcp-spawner")
            self.assertEqual(res.server_pid, expected_pid)
            self.assertEqual(res.harness_root_pids, (expected_viewer,))

    def test_external_spawner_exact_one_uniqueness_refuses_immediately(self) -> None:
        proc_root = self.root / "fake-proc"
        self.replace(server_bindings, "PROC_ROOT", proc_root)
        self.replace(role_launch_confirmation, "BINDING_CONFIRM_WAIT_S", 5.0)
        seat_id, req_id = str(uuid.uuid4()), str(uuid.uuid4())
        fwd_a, fwd_b = _live_pids(self, 2)
        gw_pid, gw_start, viewer_pid = 60200, "gw-start", 60201
        _write_fake_proc(
            proc_root,
            {
                gw_pid: (1, gw_start, b"", b"external-daemon"),
                viewer_pid: (1, "v-start", f"PASEO_AGENT_ID={seat_id}\x00".encode(), b"acp-viewer"),
                fwd_a: (gw_pid, "fa-start", b"", _FORWARDER_CMDLINE),
                fwd_b: (gw_pid, "fb-start", b"", _FORWARDER_CMDLINE),
            },
        )
        gw_anc = [ProcessAncestor(pid=gw_pid, processStart=gw_start)]
        for name, pid, start in (("a.json", fwd_a, "fa-start"), ("b.json", fwd_b, "fb-start")):
            _write_binding_file(
                self.config,
                name,
                pid=pid,
                proc_start=start,
                parent_pid=gw_pid,
                parent_start=gw_start,
                ancestors=gw_anc,
                agent_id=seat_id,
                request_id=req_id,
            )
        with patch.object(role_launch_confirmation.time, "sleep") as sleep_mock:
            result = confirm_seat_binding(self.config, seat_id, req_id)
        sleep_mock.assert_not_called()
        self.assertFalse(result.confirmed)
        self.assertEqual(result.reason, "multiple-bound-servers")
        self.assertIn(str(fwd_a), result.detail or "")
        self.assertIn(str(fwd_b), result.detail or "")

    def test_direct_harness_foreign_and_unreadable_take_precedence_over_external_match(
        self,
    ) -> None:
        proc_root = self.root / "fake-proc"
        self.replace(server_bindings, "PROC_ROOT", proc_root)
        seat_id, req_id, foreign_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        ext_fwd, direct_bad = _live_pids(self, 2)
        gw_pid, gw_start, hpid, hstart = 60300, "gw-start", 60301, "h-start"
        _write_fake_proc(
            proc_root,
            {
                gw_pid: (1, gw_start, b"", b"external-daemon"),
                hpid: (1, hstart, f"PASEO_AGENT_ID={seat_id}\x00".encode(), b"direct-harness"),
                ext_fwd: (gw_pid, "ext-start", b"", _FORWARDER_CMDLINE),
                direct_bad: (hpid, "bad-start", b"", _FORWARDER_CMDLINE),
            },
        )
        _write_binding_file(
            self.config,
            "external-own.json",
            pid=ext_fwd,
            proc_start="ext-start",
            parent_pid=gw_pid,
            parent_start=gw_start,
            ancestors=[ProcessAncestor(pid=gw_pid, processStart=gw_start)],
            agent_id=seat_id,
            request_id=req_id,
        )
        foreign_path = _write_binding_file(
            self.config,
            "direct-foreign.json",
            pid=direct_bad,
            proc_start="bad-start",
            parent_pid=hpid,
            parent_start=hstart,
            ancestors=[ProcessAncestor(pid=hpid, processStart=hstart)],
            agent_id=foreign_id,
            request_id=str(uuid.uuid4()),
        )
        foreign_res = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertFalse(foreign_res.confirmed)
        self.assertEqual(foreign_res.reason, "foreign-binding")
        self.assertEqual(foreign_res.foreign_agent_ids, (foreign_id,))

        foreign_path.unlink()
        _write_binding_file(
            self.config,
            "direct-unreadable.json",
            pid=direct_bad,
            proc_start="bad-start",
            parent_pid=hpid,
            parent_start=hstart,
            ancestors=[ProcessAncestor(pid=hpid, processStart=hstart)],
            binding_state="unreadable",
            unreadable_reason="bad binding",
        )
        unreadable_res = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertFalse(unreadable_res.confirmed)
        self.assertEqual(unreadable_res.reason, "unreadable-binding")

    def test_external_spawner_refuses_recycled_parent_and_unreadable_same_uid_ancestor(
        self,
    ) -> None:
        proc_root = self.root / "fake-proc"
        self.replace(server_bindings, "PROC_ROOT", proc_root)
        seat_id, req_id = str(uuid.uuid4()), str(uuid.uuid4())
        (fwd_pid,) = _live_pids(self, 1)
        gw_pid, sys_pid, viewer_pid = 60400, 60401, 60402
        _write_fake_proc(
            proc_root,
            {
                sys_pid: (1, "sys-start", b"", b"systemd"),
                gw_pid: (sys_pid, "gw-live-start", b"", b"external-daemon"),
                viewer_pid: (1, "v-start", f"PASEO_AGENT_ID={seat_id}\x00".encode(), b"acp-viewer"),
                fwd_pid: (gw_pid, "fwd-start", b"", _FORWARDER_CMDLINE),
            },
        )
        (proc_root / str(sys_pid) / "environ").unlink()
        (proc_root / str(sys_pid) / "environ").mkdir()

        # Recycled direct parentPid refuses unreadable-binding even if live environ had foreign id.
        path = _write_binding_file(
            self.config,
            "fwd.json",
            pid=fwd_pid,
            proc_start="fwd-start",
            parent_pid=gw_pid,
            parent_start="gw-older-start",
            ancestors=[ProcessAncestor(pid=gw_pid, processStart="gw-older-start")],
            agent_id=seat_id,
            request_id=req_id,
        )
        recycled = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertFalse(recycled.confirmed)
        self.assertEqual(recycled.reason, "unreadable-binding")
        self.assertIn(str(gw_pid), recycled.detail or "")

        # Non-same-UID unreadable ancestor is skipped; same-UID unreadable ancestor fails closed.
        path.unlink()
        _write_binding_file(
            self.config,
            "fwd.json",
            pid=fwd_pid,
            proc_start="fwd-start",
            parent_pid=gw_pid,
            parent_start="gw-live-start",
            ancestors=[
                ProcessAncestor(pid=gw_pid, processStart="gw-live-start"),
                ProcessAncestor(pid=sys_pid, processStart="sys-start"),
            ],
            agent_id=seat_id,
            request_id=req_id,
        )
        uids = {gw_pid: os.getuid(), sys_pid: os.getuid() + 1}
        self.replace(server_bindings, "_process_uid", lambda pid: uids.get(pid, os.getuid()))
        ok = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertTrue(ok.confirmed)
        self.assertEqual(ok.ancestry_skipped_reason, "external-mcp-spawner")

        uids[sys_pid] = os.getuid()
        blocked = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertFalse(blocked.confirmed)
        self.assertEqual(blocked.reason, "unreadable-binding")
        self.assertIn(str(sys_pid), blocked.detail or "")

    def test_transient_empty_roots_defers_sibling_refusal_until_roots_appear_or_deadline(
        self,
    ) -> None:
        proc_root = self.root / "fake-proc"
        self.replace(server_bindings, "PROC_ROOT", proc_root)
        seat_id, req_id, other_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        own_fwd, other_fwd = _live_pids(self, 2)
        gw_pid, gw_start, viewer_pid = 60500, "gw-start", 60501
        _write_fake_proc(
            proc_root,
            {
                gw_pid: (1, gw_start, b"", b"external-daemon"),
                own_fwd: (gw_pid, "own-start", b"", _FORWARDER_CMDLINE),
                other_fwd: (gw_pid, "other-start", b"", _FORWARDER_CMDLINE),
            },
        )
        gw_anc = [ProcessAncestor(pid=gw_pid, processStart=gw_start)]
        _write_binding_file(
            self.config,
            "own.json",
            pid=own_fwd,
            proc_start="own-start",
            parent_pid=gw_pid,
            parent_start=gw_start,
            ancestors=gw_anc,
            agent_id=seat_id,
            request_id=req_id,
        )
        _write_binding_file(
            self.config,
            "other.json",
            pid=other_fwd,
            proc_start="other-start",
            parent_pid=gw_pid,
            parent_start=gw_start,
            ancestors=gw_anc,
            agent_id=other_id,
            request_id=str(uuid.uuid4()),
        )

        # Tick 1 sees roots == [] with shared daemon parent (pending); tick 2 sees viewer root and confirms.
        calls = 0

        def roots_by_tick(_aid: str) -> list[ProcessAncestor]:
            nonlocal calls
            calls += 1
            if calls == 1:
                return []
            return [ProcessAncestor(pid=viewer_pid, processStart="v-start")]

        with patch.object(role_launch_confirmation, "harness_root_pids", side_effect=roots_by_tick):
            confirmed = confirm_seat_binding(self.config, seat_id, req_id, wait_s=0.2, poll_s=0.005)
        self.assertEqual(calls, 2)
        self.assertTrue(confirmed.confirmed)
        self.assertIs(confirmed.ancestry_checked, False)
        self.assertEqual(confirmed.ancestry_skipped_reason, "external-mcp-spawner")
        self.assertEqual(confirmed.harness_root_pids, (viewer_pid,))

        # Persistent roots == [] through poll deadline still fails closed with multiple-bound-servers.
        with patch.object(role_launch_confirmation, "harness_root_pids", return_value=[]):
            refused = confirm_seat_binding(self.config, seat_id, req_id, wait_s=0.03, poll_s=0.01)
        self.assertFalse(refused.confirmed)
        self.assertEqual(refused.reason, "multiple-bound-servers")
        self.assertEqual(refused.foreign_agent_ids, (other_id,))

    def test_external_spawner_foreign_ancestor_retries_once_then_archives_both(self) -> None:
        proc_root = self.root / "fake-proc"
        self.replace(server_bindings, "PROC_ROOT", proc_root)
        other_seat = str(uuid.uuid4())
        gw_pid, gw_start = 60600, "gw-start"
        attempts: list[str] = []

        def on_launch(command: str, payload: dict[str, Any]) -> None:
            if command != "agent-create" or "prompt" in payload:
                return
            aid, req_id = payload["agentId"], payload["labels"]["ar.request-id"]
            attempts.append(aid)
            viewer_pid = 60610 + len(attempts)
            live_pid = os.getpid()
            _write_fake_proc(
                proc_root,
                {
                    gw_pid: (1, gw_start, f"PASEO_AGENT_ID={other_seat}\x00".encode(), b"daemon"),
                    viewer_pid: (
                        1,
                        f"v-{len(attempts)}",
                        f"PASEO_AGENT_ID={aid}\x00".encode(),
                        b"acp",
                    ),
                    live_pid: (gw_pid, "self-start", b"", _FORWARDER_CMDLINE),
                },
            )
            _write_binding_file(
                self.config,
                f"ext-foreign-{len(attempts)}.json",
                pid=live_pid,
                proc_start="self-start",
                parent_pid=gw_pid,
                parent_start=gw_start,
                ancestors=[ProcessAncestor(pid=gw_pid, processStart=gw_start)],
                agent_id=aid,
                request_id=req_id,
            )

        self.runtime.observer = on_launch
        request = self.request("worker")
        status, public = self.dispatch(request)
        receipt = self.receipt(request)
        self.assertEqual((status, public["status"]), (502, "rejected"))
        self.assertEqual((len(attempts), self._live_agents()), (2, []))
        confirmation = receipt["bindingConfirmation"]
        self.assertEqual(confirmation["reason"], "foreign-binding")
        self.assertIs(confirmation["ancestryChecked"], True)
        self.assertEqual(confirmation["foreignAgentIds"], [other_seat])
        self.assertIn(str(gw_pid), public["detail"])
        self.assertIn("PASEO_AGENT_ID", public["detail"])


class _OpenHeldSeatsStub:
    """Minimal SeatCreation double proving open-held retries once and never confirms detached."""

    def __init__(self, on_create_unopened: Any) -> None:
        self.created, self.archived, self.opened = [], [], []
        self._on_create_unopened = on_create_unopened

    def create(self, call: Any) -> LaunchOutcome:
        raise AssertionError(f"unexpected direct create: {call}")

    def create_unopened(self, call: Any) -> LaunchOutcome:
        aid = str(call["agent"]["agentId"])
        self.created.append(aid)
        self._on_create_unopened(aid, str(call["agent"]["labels"]["ar.request-id"]))
        return LaunchOutcome(kind="created", execution={"agentId": aid})

    def open_confirmed(self, call: Any) -> LaunchOutcome:
        aid = str(call["agent"]["agentId"])
        self.opened.append(aid)
        return LaunchOutcome(kind="created", execution={"agentId": aid})

    def archive(self, agent_id: str) -> None:
        self.archived.append(agent_id)


class TestDetachedExternalSpawnerConfirmation(_LaunchFixture):
    """L81-R2: create-only, outside-roots, settled detached seat-server fallback."""

    def _seed_external(
        self, seat_id: str, gw_pid: int, viewer_pid: int, gw_env: bytes = b"PATH=/usr/bin\x00"
    ) -> list[ProcessAncestor]:
        proc_root = self.root / "fake-proc"
        self.replace(server_bindings, "PROC_ROOT", proc_root)
        _write_fake_proc(
            proc_root,
            {
                gw_pid: (1, "gw-start", gw_env, b"external-daemon"),
                viewer_pid: (1, "v-start", f"PASEO_AGENT_ID={seat_id}\x00".encode(), b"acp-viewer"),
            },
        )
        return [ProcessAncestor(pid=gw_pid, processStart="gw-start")]

    def _write_rec(
        self, name: str, pid: int, seat_req: tuple[str, str], anc: list[ProcessAncestor], **kw: Any
    ) -> Any:
        return _write_binding_file(
            self.config,
            name,
            pid=pid,
            proc_start=f"start-{pid}",
            parent_pid=anc[0].pid,
            parent_start=anc[0].processStart,
            ancestors=anc,
            agent_id=seat_req[0],
            request_id=seat_req[1],
            detached=kw.get("detached", True),
        )

    def _confirm(self, seat_id: str, req_id: str, **kw: Any) -> Any:
        kw.setdefault("wait_s", 0.3)
        kw.setdefault("poll_s", 0.01)
        kw.setdefault("allow_detached_external", True)
        kw.setdefault("detached_settle_s", 0.04)
        return confirm_seat_binding(self.config, seat_id, req_id, **kw)

    def _run_with_tick2(self, seat_id: str, req_id: str, add_on_tick2: Any) -> Any:
        real_live = role_launch_confirmation.live_server_bindings
        ticks = 0

        def on_tick(cfg: Any) -> Any:
            nonlocal ticks
            ticks += 1
            if ticks == 2:
                add_on_tick2()
            return real_live(cfg)

        with patch.object(role_launch_confirmation, "live_server_bindings", side_effect=on_tick):
            res = self._confirm(seat_id, req_id, wait_s=0.5, detached_settle_s=0.2)
        self.assertEqual(ticks, 2)
        return res

    def test_detached_external_fallback_confirms_after_settle_window(self) -> None:
        seat_id, req_id, other_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        det_pid, other_det = _live_pids(self, 2)
        gw_anc = self._seed_external(seat_id, 61100, 61101)
        self._write_rec("own-det.json", det_pid, (seat_id, req_id), gw_anc)
        self._write_rec("other-det.json", other_det, (other_id, str(uuid.uuid4())), gw_anc)
        res = self._confirm(seat_id, req_id)
        self.assertEqual(
            (res.confirmed, res.ancestry_checked, res.ancestry_skipped_reason, res.server_pid),
            (True, False, "external-mcp-spawner-detached-seat", det_pid),
        )
        self.assertEqual(res.harness_root_pids, (61101,))
        self.assertGreaterEqual(res.wait_ms, 35)

    def test_attached_forwarder_under_roots_wins_before_settle_window(self) -> None:
        seat_id, req_id = str(uuid.uuid4()), str(uuid.uuid4())
        det_pid, fwd_pid = _live_pids(self, 2)
        gw_anc = self._seed_external(seat_id, 61200, 61201)
        root_anc = [ProcessAncestor(pid=61201, processStart="v-start")]
        self._write_rec("det.json", det_pid, (seat_id, req_id), gw_anc)
        res = self._run_with_tick2(
            seat_id,
            req_id,
            lambda: self._write_rec(
                "fwd.json", fwd_pid, (seat_id, req_id), root_anc, detached=False
            ),
        )
        self.assertEqual(
            (res.confirmed, res.ancestry_checked, res.ancestry_skipped_reason, res.server_pid),
            (True, True, None, fwd_pid),
        )
        self.assertEqual(res.harness_root_pids, (61201,))

    def test_attached_external_forwarder_wins_before_settle_window(self) -> None:
        seat_id, req_id = str(uuid.uuid4()), str(uuid.uuid4())
        det_pid, fwd_pid = _live_pids(self, 2)
        gw_anc = self._seed_external(seat_id, 61300, 61301)
        self._write_rec("det.json", det_pid, (seat_id, req_id), gw_anc)
        res = self._run_with_tick2(
            seat_id,
            req_id,
            lambda: self._write_rec("fwd.json", fwd_pid, (seat_id, req_id), gw_anc, detached=False),
        )
        self.assertEqual(
            (res.confirmed, res.ancestry_checked, res.ancestry_skipped_reason, res.server_pid),
            (True, False, "external-mcp-spawner", fwd_pid),
        )

    def test_direct_harness_foreign_binding_during_settle_window_refuses_immediately(self) -> None:
        seat_id, req_id, foreign_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        det_pid, bad_pid = _live_pids(self, 2)
        gw_anc = self._seed_external(seat_id, 61400, 61401)
        root_anc = [ProcessAncestor(pid=61401, processStart="v-start")]
        self._write_rec("det.json", det_pid, (seat_id, req_id), gw_anc)
        res = self._run_with_tick2(
            seat_id,
            req_id,
            lambda: self._write_rec(
                "foreign.json", bad_pid, (foreign_id, str(uuid.uuid4())), root_anc, detached=False
            ),
        )
        self.assertEqual(
            (res.confirmed, res.reason, res.ancestry_checked, res.foreign_agent_ids),
            (False, "foreign-binding", True, (foreign_id,)),
        )

    def test_disappearing_detached_server_resets_settle_timer_and_times_out(self) -> None:
        seat_id, req_id = str(uuid.uuid4()), str(uuid.uuid4())
        (det_pid,) = _live_pids(self, 1)
        gw_anc = self._seed_external(seat_id, 61500, 61501)
        det_path = self._write_rec("det.json", det_pid, (seat_id, req_id), gw_anc)
        real_live = role_launch_confirmation.live_server_bindings
        clock = iter([0.0, 0.0, 0.0, 0.6, 0.6, 0.7, 0.7, 1.2, 1.2])
        ticks = 0

        def on_tick(cfg: Any) -> Any:
            nonlocal ticks
            ticks += 1
            if ticks == 2:
                det_path.unlink()
            elif ticks == 3:
                self._write_rec("det.json", det_pid, (seat_id, req_id), gw_anc)
            return real_live(cfg)

        with (
            patch.object(role_launch_confirmation, "live_server_bindings", side_effect=on_tick),
            patch.object(role_launch_confirmation.time, "monotonic", side_effect=clock),
            patch.object(role_launch_confirmation.time, "sleep"),
        ):
            res = self._confirm(seat_id, req_id, wait_s=1.2, poll_s=0.1, detached_settle_s=1.0)
        self.assertEqual((res.confirmed, res.reason), (False, "binding-not-registered"))

    def test_open_held_mode_never_confirms_on_detached_record_and_retries_once(self) -> None:
        seat_id, req_id = str(uuid.uuid4()), str(uuid.uuid4())
        (det_pid,) = _live_pids(self, 1)
        gw_anc = self._seed_external(seat_id, 61600, 61601)
        self._write_rec("det-1.json", det_pid, (seat_id, req_id), gw_anc)
        self.replace(role_launch_confirmation, "DETACHED_SEAT_SETTLE_S", 0.0)
        direct = confirm_seat_binding(self.config, seat_id, req_id, wait_s=0.04, poll_s=0.01)
        self.assertEqual((direct.confirmed, direct.reason), (False, "binding-not-registered"))

        def on_retry(aid: str, rid: str) -> None:
            self._write_rec(
                "det-2.json", det_pid, (aid, rid), self._seed_external(aid, 61600, 61602)
            )

        seats = _OpenHeldSeatsStub(on_retry)
        call: dict[str, Any] = {
            "agent": {
                "agentId": seat_id,
                "provider": "codex",
                "idempotencyKey": f"ar-role-launch:{req_id}",
                "labels": {"ar.request-id": req_id},
                "prompt": "Open held seat.",
                "mcpServers": {
                    TOOL_SERVER_NAME: {
                        "type": "stdio",
                        "command": "/usr/bin/python3",
                        "args": ["-I", "-S", "/pkg/forwarder.py", "--seat", seat_id],
                        "env": {AGENT_ID_VARIABLE: seat_id, REQUEST_ID_VARIABLE: req_id},
                    }
                },
            }
        }
        ctx = SeatCreationContext(seats, True, None, LaunchExecutionPolicy(mode="open-held"))
        outcome = execute_confirmed_launch(self.config, call, ctx)
        self.assertEqual((outcome.kind, len(seats.created), seats.opened), ("refused", 1, []))
        self.assertEqual(len(seats.archived), 2)
        assert outcome.binding_confirmation is not None
        self.assertEqual(
            (outcome.binding_confirmation["reason"], outcome.binding_confirmation["retried"]),
            ("binding-not-registered", True),
        )

    def test_detached_fallback_uniqueness_foreign_ancestor_and_exclusions(self) -> None:
        seat_id, req_id, foreign_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        det_a, det_b = _live_pids(self, 2)
        gw_anc = self._seed_external(seat_id, 61700, 61701)
        p1 = self._write_rec("a.json", det_a, (seat_id, req_id), gw_anc)
        p2 = self._write_rec("b.json", det_b, (seat_id, req_id), gw_anc)
        with patch.object(role_launch_confirmation.time, "sleep") as sleep_mock:
            multi = self._confirm(seat_id, req_id, detached_settle_s=0.5)
        sleep_mock.assert_not_called()
        self.assertEqual((multi.confirmed, multi.reason), (False, "multiple-bound-servers"))
        self.assertIn(str(det_a), multi.detail or "")
        self.assertIn(str(det_b), multi.detail or "")

        p2.unlink()
        self._seed_external(seat_id, 61700, 61701, f"PASEO_AGENT_ID={foreign_id}\x00".encode())
        with patch.object(role_launch_confirmation.time, "sleep") as sleep_mock:
            bad = self._confirm(seat_id, req_id, detached_settle_s=0.5)
        sleep_mock.assert_not_called()
        self.assertEqual(
            (bad.confirmed, bad.reason, bad.ancestry_checked, bad.foreign_agent_ids),
            (False, "foreign-binding", True, (foreign_id,)),
        )

        # Recycled direct parentPid refuses unreadable-binding immediately on detached path too.
        p1.unlink()
        self._seed_external(seat_id, 61700, 61701)
        stale_anc = [ProcessAncestor(pid=61700, processStart="gw-older-start")]
        recycled_path = self._write_rec("recycled.json", det_a, (seat_id, req_id), stale_anc)
        with patch.object(role_launch_confirmation.time, "sleep") as sleep_mock:
            unreadable = self._confirm(seat_id, req_id, detached_settle_s=0.5)
        sleep_mock.assert_not_called()
        self.assertEqual((unreadable.confirmed, unreadable.reason), (False, "unreadable-binding"))

        recycled_path.unlink()
        under = self._write_rec(
            "under.json",
            det_a,
            (seat_id, req_id),
            [ProcessAncestor(pid=61701, processStart="v-start")],
        )
        under_res = self._confirm(seat_id, req_id, wait_s=0.02, detached_settle_s=0.0)
        self.assertEqual((under_res.confirmed, under_res.reason), (False, "binding-not-registered"))

        under.unlink()
        self._write_rec("ext.json", det_a, (seat_id, req_id), gw_anc)
        for fake_roots in ([], None):
            with patch.object(
                role_launch_confirmation, "harness_root_pids", return_value=fake_roots
            ):
                blocked = self._confirm(seat_id, req_id, wait_s=0.02, detached_settle_s=0.0)
            self.assertEqual((blocked.confirmed, blocked.reason), (False, "binding-not-registered"))

    def test_execute_confirmed_launch_create_confirms_detached_external_in_one_attempt(
        self,
    ) -> None:
        self.replace(role_launch_confirmation, "BINDING_CONFIRM_WAIT_S", 0.3)
        self.replace(role_launch_confirmation, "BINDING_CONFIRM_POLL_S", 0.01)
        self.replace(role_launch_confirmation, "DETACHED_SEAT_SETTLE_S", 0.03)
        (det_pid,) = _live_pids(self, 1)

        def on_launch(command: str, payload: dict[str, Any]) -> None:
            if command != "agent-create" or "prompt" in payload:
                return
            aid, rid = payload["agentId"], payload["labels"]["ar.request-id"]
            self._write_rec("srv.json", det_pid, (aid, rid), self._seed_external(aid, 61800, 61801))

        self.runtime.observer = on_launch
        request = self.request("worker")
        status, public = self.dispatch(request)
        confirmation = self.receipt(request)["bindingConfirmation"]
        self.assertEqual((status, public["status"]), (200, "running"))
        self.assertEqual(
            (
                confirmation["status"],
                confirmation["retried"],
                confirmation["archivedAgentIds"],
                confirmation["ancestryChecked"],
                confirmation["ancestrySkippedReason"],
                confirmation["serverPid"],
                confirmation["harnessRootPids"],
            ),
            ("confirmed", False, [], False, "external-mcp-spawner-detached-seat", det_pid, [61801]),
        )


class TestCapabilityProtectedAncestors(_LaunchFixture):
    """Capability-protected same-UID ancestor skip and refusal coverage on external spawners."""

    def _patch_env_errors(self, errors: dict[Path, BaseException]) -> None:
        real_read_bytes = Path.read_bytes

        def _read_bytes(path_self: Path) -> bytes:
            if path_self in errors:
                raise errors[path_self]
            return real_read_bytes(path_self)

        self.replace(Path, "read_bytes", _read_bytes)

    def _seed_tree(
        self,
        proc_root: Path,
        seat_id: str,
        pids: tuple[int, int, int],
        *,
        above_pid: int | None = None,
    ) -> None:
        sup_pid, gw_pid, viewer_pid = pids
        entries: dict[int, tuple[int, str, bytes, bytes]] = {
            sup_pid: (above_pid or 1, "sup-start", b"", b"supervisor"),
            gw_pid: (sup_pid, "gw-start", b"PATH=/usr/bin\x00", b"external-daemon"),
            viewer_pid: (1, "v-start", f"PASEO_AGENT_ID={seat_id}\x00".encode(), b"acp-viewer"),
        }
        if above_pid is not None:
            entries[above_pid] = (1, "above-start", b"", b"session")
        _write_fake_proc(proc_root, entries)

    def _write_ext(
        self, name: str, pid: int, seat_req: tuple[str, str], anc: list[ProcessAncestor], **kw: Any
    ) -> Path:
        return _write_binding_file(
            self.config,
            name,
            pid=pid,
            proc_start=f"start-{pid}",
            parent_pid=anc[0].pid,
            parent_start=anc[0].processStart,
            ancestors=anc,
            agent_id=seat_req[0],
            request_id=seat_req[1],
            detached=kw.get("detached", False),
        )

    def test_attached_and_detached_confirm_across_capability_protected_deeper_and_direct_parent(
        self,
    ) -> None:
        proc_root = self.root / "fake-proc"
        self.replace(server_bindings, "PROC_ROOT", proc_root)
        seat_id, req_id = str(uuid.uuid4()), str(uuid.uuid4())
        fwd_pid, det_pid = _live_pids(self, 2)
        sup_pid, gw_pid, viewer_pid = 62100, 62101, 62102
        self._seed_tree(proc_root, seat_id, (sup_pid, gw_pid, viewer_pid))
        (proc_root / str(sup_pid) / "status").write_text("CapPrm:\t0000000800000000\n")
        self._patch_env_errors(
            {proc_root / str(sup_pid) / "environ": PermissionError(errno.EACCES, "denied")}
        )
        sup_anc = ProcessAncestor(pid=sup_pid, processStart="sup-start")
        gw_anc = [ProcessAncestor(pid=gw_pid, processStart="gw-start"), sup_anc]

        fwd_path = self._write_ext("fwd.json", fwd_pid, (seat_id, req_id), gw_anc)
        attached = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertEqual(
            (
                attached.confirmed,
                attached.ancestry_checked,
                attached.ancestry_skipped_reason,
                attached.skipped_ancestors,
            ),
            (True, False, "external-mcp-spawner", ((sup_pid, "capability-protected"),)),
        )

        # Detached seat server reparented directly to capability-protected parentPid settles cleanly.
        fwd_path.unlink()
        (proc_root / "self").mkdir(parents=True, exist_ok=True)
        (proc_root / "self" / "status").write_text("CapEff:\t0000000000000000\n")
        self._write_ext("det.json", det_pid, (seat_id, req_id), [sup_anc], detached=True)
        detached = confirm_seat_binding(
            self.config,
            seat_id,
            req_id,
            wait_s=0.3,
            poll_s=0.01,
            allow_detached_external=True,
            detached_settle_s=0.03,
        )
        self.assertEqual(
            (
                detached.confirmed,
                detached.ancestry_checked,
                detached.ancestry_skipped_reason,
                detached.skipped_ancestors,
            ),
            (
                True,
                False,
                "external-mcp-spawner-detached-seat",
                ((sup_pid, "capability-protected"),),
            ),
        )

    def test_capability_protected_refusals_and_foreign_above_or_below(self) -> None:
        proc_root = self.root / "fake-proc"
        self.replace(server_bindings, "PROC_ROOT", proc_root)
        seat_id, req_id, foreign_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        (fwd_pid,) = _live_pids(self, 1)
        sup_pid, gw_pid, viewer_pid, above_pid = 62200, 62201, 62202, 62203
        self._seed_tree(proc_root, seat_id, (sup_pid, gw_pid, viewer_pid), above_pid=above_pid)
        errors: dict[Path, BaseException] = {
            proc_root / str(sup_pid) / "environ": PermissionError(errno.EACCES, "denied")
        }
        self._patch_env_errors(errors)
        (proc_root / "self").mkdir(parents=True, exist_ok=True)
        sup_anc = ProcessAncestor(pid=sup_pid, processStart="sup-start")
        chain = [
            ProcessAncestor(pid=gw_pid, processStart="gw-start"),
            sup_anc,
            ProcessAncestor(pid=above_pid, processStart="above-start"),
        ]
        fwd_path = self._write_ext("fwd.json", fwd_pid, (seat_id, req_id), chain)

        for sup_status, self_status in (
            ("CapPrm:\t0000000000000000\n", "CapEff:\t0000000000000000\n"),
            ("CapPrm:\t0000000800000000\n", "CapEff:\t0000000800000000\n"),
            ("Name:\tmissing-cap\n", "CapEff:\t0000000000000000\n"),
            ("CapPrm:\tzzzz\n", "CapEff:\t0000000000000000\n"),
        ):
            (proc_root / str(sup_pid) / "status").write_text(sup_status)
            (proc_root / "self" / "status").write_text(self_status)
            refused = confirm_seat_binding(self.config, seat_id, req_id)
            self.assertEqual(
                (refused.confirmed, refused.reason, refused.skipped_ancestors),
                (False, "unreadable-binding", ()),
            )

        (proc_root / str(sup_pid) / "status").write_text("CapPrm:\t0000000800000000\n")
        errors[proc_root / str(sup_pid) / "environ"] = OSError(errno.EIO, "i/o error")
        eio_res = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertEqual((eio_res.confirmed, eio_res.reason), (False, "unreadable-binding"))

        errors[proc_root / str(sup_pid) / "environ"] = PermissionError(errno.EACCES, "denied")
        foreign_env = f"PASEO_AGENT_ID={foreign_id}\x00".encode()
        (proc_root / str(gw_pid) / "environ").write_bytes(foreign_env)
        below = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertEqual(
            (below.confirmed, below.reason, below.foreign_agent_ids, below.skipped_ancestors),
            (False, "foreign-binding", (foreign_id,), ((sup_pid, "capability-protected"),)),
        )

        (proc_root / str(gw_pid) / "environ").write_bytes(b"PATH=/usr/bin\x00")
        (proc_root / str(above_pid) / "environ").write_bytes(foreign_env)
        above = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertEqual(
            (above.confirmed, above.reason, above.foreign_agent_ids, above.skipped_ancestors),
            (False, "foreign-binding", (foreign_id,), ((sup_pid, "capability-protected"),)),
        )

        # Direct parentPid recycled between environ and status refuses unreadable-binding.
        fwd_path.unlink()
        self._write_ext("direct-recycled.json", fwd_pid, (seat_id, req_id), [sup_anc])
        real_read_text = Path.read_text

        def _recycle_on_status(path_self: Path, *args: object, **kwargs: object) -> str:
            text = real_read_text(path_self, *args, **kwargs)  # type: ignore[arg-type]
            if path_self == proc_root / str(sup_pid) / "status":
                fields = ["S", "1"] + ["0"] * 17 + ["sup-recycled"]
                (proc_root / str(sup_pid) / "stat").write_text(
                    f"{sup_pid} (proc) {' '.join(fields)}\n"
                )
            return text

        with patch.object(Path, "read_text", _recycle_on_status):
            recycled = confirm_seat_binding(self.config, seat_id, req_id)
        self.assertEqual(
            (recycled.confirmed, recycled.reason, recycled.skipped_ancestors),
            (False, "unreadable-binding", ()),
        )
