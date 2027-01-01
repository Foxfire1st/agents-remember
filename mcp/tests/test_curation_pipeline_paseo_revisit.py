"""Paseo 0.17.4 revisit triggers, isolated impact reads, and BatchModelClient abort tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agents_remember.application import agent_binding
from agents_remember.application.curation_pipeline.backends.preflight import (
    SUPPORTED_HOST_SEAT_HARNESS,
    host_seat_exclusion_error,
    pinned_paseo_version,
    unsupported_host_seat_reason,
)
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.config import HarnessAbort, StopReason
from agents_remember.kernel.agentic_settings import CuratorProfileSettings
from agents_remember.kernel.primitives import paseo_host_contract
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.mcp.tools.knowledge import knowledge_read_payload
from agents_remember.mcp.tools.knowledge_views.read_request import ReadToolRequest
from agents_remember.serving.paseo.paseo_packages import installed_lock_matches
from curation_pipeline_repair_fixtures import ScriptedBackend, build_paseo_impact_fixture


def _assert_batch_abort_branches(tc: unittest.TestCase) -> None:
    client = BatchModelClient(backend=ScriptedBackend([]), system_prompt="sys")
    cases = (
        ("permission_refused", False, "", StopReason.PERMISSION_REFUSED),
        ("", True, "", StopReason.PERMISSION_REFUSED),
        ("slice_overflow:too_big", False, "", StopReason.SLICE_OVERFLOW),
        ("json_invalid", False, "bad", StopReason.LLM_SCHEMA_INVALID),
        ("timeout", False, "", StopReason.BACKEND_ERROR),
    )
    for err, tool, detail, expected_reason in cases:
        res = SimpleNamespace(error=err, tool_calls_detected=tool, json_error_detail=detail)
        with tc.assertRaises(HarnessAbort) as ctx:
            client._abort_failed_result("p", "s", res)
        tc.assertEqual(ctx.exception.stop_reason, expected_reason)


class CurationPipelinePaseoRevisitTests(unittest.TestCase):
    def _assert_paseo_0174_anchors(self) -> None:
        contract_json = (
            Path(__file__).resolve().parents[1]
            / "src/agents_remember/package_data/paseo_host/contract.json"
        )
        raw_contract = json.loads(contract_json.read_text(encoding="utf-8"))

        with self.subTest("pin-only anchor surface detects Paseo version move off 0.17.4"):
            self.assertEqual(raw_contract["package"], "@getpaseo/cli")
            self.assertEqual(
                (
                    raw_contract["version"],
                    paseo_host_contract.PASEO_VERSION,
                    pinned_paseo_version(),
                ),
                ("0.17.4", "0.17.4", "0.17.4"),
            )
            with patch(
                "agents_remember.application.curation_pipeline.backends.preflight.PASEO_VERSION",
                "0.18.0",
            ):
                self.assertEqual(pinned_paseo_version(), "0.18.0")
                self.assertIn("0.18.0", unsupported_host_seat_reason("CloudCodex", "codex"))
            with tempfile.TemporaryDirectory() as tmp:
                prefix = Path(tmp)
                (prefix / "package-lock.json").write_text('{"version":"0.18.0"}', encoding="utf-8")
                self.assertFalse(installed_lock_matches(prefix))

        with self.subTest("exclusion-only anchor surface proves Claude-only exclusion"):
            self.assertEqual(SUPPORTED_HOST_SEAT_HARNESS, "claude")
            rule, excl_fn = (
                agent_binding.other_product_rule(),
                agent_binding.launch_server_exclusion,
            )
            claude_excl = excl_fn("claude", servers=(), denied_rules=(rule,))
            self.assertTrue(
                claude_excl is not None and agent_binding.exclusion_keeps_copy_out(claude_excl)
            )
            for unsupported in ("codex", "hermes", "gemini", "pi"):
                self.assertIsNone(excl_fn(unsupported, servers=(), denied_rules=(rule,)))
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                config = McpRuntimeConfig(
                    config_path=root / "cfg.json",
                    workspace_root=root,
                    coordination_root=root / "coord",
                    transcript_root=root / "logs",
                )
                codex_profile = CuratorProfileSettings(
                    kind="host_seat", harness="codex", model="gpt-5.4", max_context=200000
                )
                err = host_seat_exclusion_error("CloudCodex", codex_profile, config)
                assert err is not None and "0.17.4" in err and "claude" in err

    def test_paseo_0174_revisit_triggers_and_isolated_impact_reads(self) -> None:
        self._assert_paseo_0174_anchors()

        with (
            self.subTest(
                "isolated knowledge_read(view='impact') surfaces INV-ZKEF8F + FAM-QDEPNF on pin-only & exclusion-only"
            ),
            tempfile.TemporaryDirectory() as tmp,
        ):
            root = Path(tmp)
            mem_dir, repos = build_paseo_impact_fixture(root)
            for label, changed_file in (
                ("pin-only", "mcp/src/agents_remember/package_data/paseo_host/contract.json"),
                ("exclusion-only", "mcp/src/agents_remember/application/agent_binding.py"),
            ):
                ans = knowledge_read_payload(
                    ReadToolRequest(
                        view="impact", memory_root=mem_dir.as_posix(), files=(changed_file,)
                    ),
                    workspace_root=root.as_posix(),
                    coordination_root=root.as_posix(),
                    repositories=repos,
                )
                self.assertEqual(ans["state"], "view", f"{label}: {ans}")
                payload_json = json.dumps(ans["payload"])
                self.assertIn("FAM-QDEPNF", payload_json, label)
                self.assertIn("INV-ZKEF8F", payload_json, label)

        with self.subTest("BatchModelClient._abort_failed_result maps all failure classes"):
            _assert_batch_abort_branches(self)
