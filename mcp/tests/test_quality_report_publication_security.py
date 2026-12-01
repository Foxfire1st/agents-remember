from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agents_remember.certification.repository_profiles.models import (
    PublishedArtifactDefinition,
)
from agents_remember.worktrees.modules.quality import (
    clean_executor,
)
from repository_profile_test_support import agents_remember_profile_execution

CANDIDATE_TREE = "c" * 40


def _profile_execution():
    return agents_remember_profile_execution(candidate_tree=CANDIDATE_TREE)


def _publish_reports(source: Path, destination: Path):
    return clean_executor._publish_reports(
        source,
        destination,
        candidate_tree=CANDIDATE_TREE,
        profile_execution=_profile_execution(),
    )


def _source(root: Path, name: str, *, attempt: str) -> Path:
    source = root / name
    source.mkdir()
    (source / "clean-quality-results.json").write_text(
        json.dumps({"status": "passed", "exitCode": 0, "attempt": attempt}) + "\n",
        encoding="utf-8",
    )
    return source


class QualityReportPublicationSecurityTests(unittest.TestCase):
    def test_export_cannot_publish_an_artifact_outside_the_profile_inventory(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "clean-quality-results.json").write_text(
                json.dumps(
                    {
                        "status": "passed",
                        "exitCode": 0,
                        "repositoryOwnedDetail": "not interpreted by the framework",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (source / "undeclared.json").write_text("{}\n", encoding="utf-8")

            with self.assertRaisesRegex(RuntimeError, "unexpected report files"):
                _publish_reports(source, root / "reports")
            self.assertFalse((root / "reports/quality-report-set.json").exists())

    def test_nested_legacy_directory_symlink_cannot_delete_external_reports(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            root = Path(temporary)
            reports = root / "reports"
            _publish_reports(_source(root, "old", attempt="old"), reports)
            pointer_before = (reports / clean_executor.REPORT_SET_MANIFEST).read_bytes()
            external = root / "external"
            external.mkdir()
            external_run = external / "python-suite@1.0.0.log"
            external_run.write_text("must survive\n", encoding="utf-8")
            (reports / "rail-evidence").symlink_to(external, target_is_directory=True)

            candidate = _source(root, "candidate", attempt="candidate")
            nested = candidate / "rail-evidence"
            nested.mkdir()
            (nested / "python-suite@1.0.0.log").write_text("candidate\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "unsafe legacy report directory"):
                _publish_reports(candidate, reports)

            self.assertEqual(external_run.read_text(encoding="utf-8"), "must survive\n")
            self.assertEqual(
                (reports / clean_executor.REPORT_SET_MANIFEST).read_bytes(),
                pointer_before,
            )

    def test_generation_symlink_cannot_substitute_external_evidence(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            root = Path(temporary)
            reports = root / "reports"
            _publish_reports(_source(root, "old", attempt="old"), reports)
            pointer_before = (reports / clean_executor.REPORT_SET_MANIFEST).read_bytes()
            candidate = _source(root, "candidate", attempt="candidate")
            names = clean_executor._validated_export_inventory(
                candidate,
                _profile_execution().admitted.canonical.profile.publishedArtifacts,
            )
            records = clean_executor._report_file_records(candidate, names)
            profile_execution = _profile_execution()
            profile_identity = clean_executor._profile_identity(profile_execution)
            dependencies = clean_executor.quality_report_dependencies(
                CANDIDATE_TREE, records, None, profile_identity
            ).model_dump(mode="json")
            generation = clean_executor._generation_digest(
                CANDIDATE_TREE,
                records,
                profile_identity,
                dependencies,
            )
            external = root / "external-generation"
            external.mkdir()
            sentinel = external / "sentinel"
            sentinel.write_text("must survive\n", encoding="utf-8")
            generation_root = reports / clean_executor.REPORT_GENERATIONS_DIRECTORY / generation
            generation_root.symlink_to(external, target_is_directory=True)

            with self.assertRaisesRegex(RuntimeError, "unsafe quality generation"):
                _publish_reports(candidate, reports)

            self.assertEqual(sentinel.read_text(encoding="utf-8"), "must survive\n")
            self.assertEqual(
                (reports / clean_executor.REPORT_SET_MANIFEST).read_bytes(),
                pointer_before,
            )

    def test_coverage_parallel_siblings_are_housekeeping_not_inventory(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            source = Path(temporary)
            (source / "coverage.data").write_bytes(b"declared")
            (source / "coverage.data.dagger.4242.X8PQQmZx").write_bytes(b"worker")
            (source / "coverage.data.dagger.pid1318922.XSnnTIpx.HDbIuTsrO2rh").write_bytes(
                b"worker-two"
            )
            artifacts = (
                PublishedArtifactDefinition(
                    path="coverage.data",
                    mediaType="application/octet-stream",
                    maxBytes=4096,
                    publisherGates=(2,),
                ),
            )

            names = clean_executor._validated_export_inventory(source, artifacts)

            self.assertEqual(names, {"coverage.data"})

    def test_coverage_parallel_allowance_is_not_a_wildcard(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            source = Path(temporary)
            (source / "coverage.data").write_bytes(b"declared")
            (source / "coverage.data.dagger.pid.X8PQQmZx").write_bytes(b"bad")
            artifacts = (
                PublishedArtifactDefinition(
                    path="coverage.data",
                    mediaType="application/octet-stream",
                    maxBytes=4096,
                    publisherGates=(2,),
                ),
            )

            with self.assertRaisesRegex(RuntimeError, "unexpected report files"):
                clean_executor._validated_export_inventory(source, artifacts)

    def test_coverage_data_above_its_declared_ceiling_is_still_refused(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            source = Path(temporary)
            (source / "coverage.data").write_bytes(b"12345678901")
            artifacts = (
                PublishedArtifactDefinition(
                    path="coverage.data",
                    mediaType="application/octet-stream",
                    maxBytes=10,
                    publisherGates=(2,),
                ),
            )

            with self.assertRaisesRegex(RuntimeError, "exceed their declared size limits"):
                clean_executor._validated_export_inventory(source, artifacts)

    def test_timeout_is_annotated_in_the_causal_report(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            source = Path(temporary)
            (source / "clean-quality-results.json").write_text(
                json.dumps(
                    {
                        "status": "failed",
                        "exitCode": 124,
                        "failedStep": "python-suite",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (source / "causal-failures.json").write_text(
                json.dumps({"status": "passed"}) + "\n", encoding="utf-8"
            )
            decoder = clean_executor.JsonExitStatusDecoderDefinition(
                decoderId="terminal-result",
                artifactPath="clean-quality-results.json",
                statusField="status",
                exitCodeField="exitCode",
                passedValue="passed",
                failedValue="failed",
                consumingGates=(1, 2, 3, 4),
            )

            clean_executor._annotate_causal_timeout(source, decoder, 124)

            payload = json.loads((source / "causal-failures.json").read_text(encoding="utf-8"))
            self.assertEqual(
                payload["timeout"],
                {"exitCode": 124, "failedStep": "python-suite"},
            )


if __name__ == "__main__":
    unittest.main()
