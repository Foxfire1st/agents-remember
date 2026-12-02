"""The content-addressed report pair: clean names, exact reuse, budget admission, atomic cleanup."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from agents_remember.application import knowledge_reports
from agents_remember.application.knowledge_reports import ReportWriteError, write_report_pair

DIGEST = "a" * 64
OTHER_DIGEST = "b" * 64
STEM = "knowledge-curation-bundle"
JSON_BYTES = b'{"bundleDigest":"sha256:' + DIGEST.encode("ascii") + b'","value":1}\n'
MD_BYTES = b"# bundle\n\nbody\n"


def _write(directory: Path, digest: str = DIGEST) -> tuple[Path, Path]:
    pair = write_report_pair(
        directory,
        STEM,
        digest,
        JSON_BYTES,
        MD_BYTES,
        budget_bytes=1024 * 1024,
    )
    return pair.report, pair.markdown_report


def test_the_pair_takes_a_colon_free_name_and_reuses_an_identical_pair(tmp_path: Path) -> None:
    report, markdown_report = _write(tmp_path)
    assert report.name == f"{STEM}-{DIGEST[:16]}.json"
    assert markdown_report.name == f"{STEM}-{DIGEST[:16]}.md"
    assert ":" not in report.name and ":" not in markdown_report.name
    before = (report.stat().st_mtime_ns, markdown_report.stat().st_mtime_ns)
    again = _write(tmp_path)
    assert (again[0], again[1]) == (report, markdown_report)
    assert (report.stat().st_mtime_ns, markdown_report.stat().st_mtime_ns) == before
    assert not list(tmp_path.glob("*.part"))


def test_a_stale_or_partial_pair_is_replaced_atomically(tmp_path: Path) -> None:
    report, markdown_report = _write(tmp_path)
    markdown_report.write_text("stale bytes\n", encoding="utf-8")
    report.write_text("{}", encoding="utf-8")
    _write(tmp_path)
    assert report.read_bytes() == JSON_BYTES
    assert markdown_report.read_bytes() == MD_BYTES
    assert not list(tmp_path.glob("*.part"))


def test_an_over_budget_pair_is_refused_before_either_file_is_created(tmp_path: Path) -> None:
    with pytest.raises(ReportWriteError) as refused:
        write_report_pair(
            tmp_path,
            STEM,
            DIGEST,
            JSON_BYTES,
            MD_BYTES,
            budget_bytes=len(JSON_BYTES) + len(MD_BYTES),
        )
    assert refused.value.residual is None
    assert list(tmp_path.iterdir()) == []


def test_a_partial_pair_missing_json_is_rebuilt_at_the_short_name(tmp_path: Path) -> None:
    markdown_report = tmp_path / f"{STEM}-{DIGEST[:16]}.md"
    markdown_report.write_bytes(f"<!-- bundleDigest: sha256:{DIGEST} -->\n".encode() + MD_BYTES)
    report, returned_markdown = _write(tmp_path)
    assert report.name == f"{STEM}-{DIGEST[:16]}.json"
    assert returned_markdown.name == f"{STEM}-{DIGEST[:16]}.md"
    assert report.read_bytes() == JSON_BYTES
    assert returned_markdown.read_bytes() == MD_BYTES
    assert not list(tmp_path.glob(f"{STEM}-{DIGEST}.json"))


def test_a_partial_pair_missing_markdown_is_rebuilt_at_the_short_name(tmp_path: Path) -> None:
    report_path = tmp_path / f"{STEM}-{DIGEST[:16]}.json"
    report_path.write_bytes(JSON_BYTES)
    report, markdown_report = _write(tmp_path)
    assert report.name == f"{STEM}-{DIGEST[:16]}.json"
    assert markdown_report.name == f"{STEM}-{DIGEST[:16]}.md"
    assert report.read_bytes() == JSON_BYTES
    assert markdown_report.read_bytes() == MD_BYTES


def test_a_16_hex_collision_falls_back_to_the_full_digest(tmp_path: Path) -> None:
    taken = tmp_path / f"{STEM}-{DIGEST[:16]}.json"
    taken.write_text(json.dumps({"bundleDigest": f"sha256:{OTHER_DIGEST}"}), encoding="utf-8")
    report, markdown_report = _write(tmp_path)
    assert report.name == f"{STEM}-{DIGEST}.json"
    assert markdown_report.name == f"{STEM}-{DIGEST}.md"
    assert json.loads(taken.read_text(encoding="utf-8"))["bundleDigest"] == (
        f"sha256:{OTHER_DIGEST}"
    )


def test_a_failed_markdown_publish_leaves_no_pair_and_no_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_replace = os.replace

    def replace(source: Path, destination: Path) -> None:
        if str(destination).endswith(".md"):
            raise OSError("injected markdown rename failure")
        real_replace(source, destination)

    monkeypatch.setattr(knowledge_reports.os, "replace", replace)
    with pytest.raises(ReportWriteError) as refused:
        _write(tmp_path)
    assert refused.value.residual is None
    assert "nothing partial was left behind" in refused.value.reason
    assert list(tmp_path.iterdir()) == []


def test_a_failed_json_publish_leaves_no_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def replace(source: Path, destination: Path) -> None:
        raise OSError("injected json rename failure")

    monkeypatch.setattr(knowledge_reports.os, "replace", replace)
    with pytest.raises(ReportWriteError) as refused:
        _write(tmp_path)
    assert refused.value.residual is None
    assert list(tmp_path.iterdir()) == []
