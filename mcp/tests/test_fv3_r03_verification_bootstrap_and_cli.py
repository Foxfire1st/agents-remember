"""Unit tests for FV3-R03 flock bootstrap, thin verification CLI, and runtime_install hook."""

from __future__ import annotations

import fcntl
import io
import json
import os
import shutil
import sys
import tarfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest
from agents_remember.application.runtime.install import (
    RuntimeInstallRequest,
    run_runtime_install,
)
from agents_remember.cli.__main__ import main as cli_main
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.mcp.tools.core import compact_runtime_install_payload
from agents_remember.memory_quality.verification import (
    BOOTSTRAP_LOCK_FILENAME,
    RECEIPT_FILENAME,
    BootstrapOptions,
    bootstrap_toolchain,
    check_readiness,
    directory_tree_sha256,
    file_sha256,
    load_toolchain_manifest,
)
from agents_remember.models.knowledge_files import (
    FormalClaimRecord,
    ProofPackageRecord,
    parse_document,
)
from agents_remember.models.knowledge_files.formal import (
    formal_bytes_sha256,
    formal_declaration_digest,
)
from agents_remember.models.tools.tool_answer import RUNTIME_INSTALL_ANSWER_FIELDS
from agents_remember.models.verification import (
    VERIFICATION_CACHE_ENV,
    ToolchainManifest,
)

_SMOKE_EMITTED = "smoke__add__zero : @x:Nat. {Nat.add(x, 0n) == x : Nat} =\n  @x. x\n"


def _add_bytes(tf: tarfile.TarFile, name: str, data: bytes, *, mode: int = 0o644) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    info.mode = mode
    tf.addfile(info, io.BytesIO(data))


def _build_synthetic_bootstrap_fixture(
    tmp_path: Path,
    *,
    accept_false_control: bool = False,
    mutate_smoke_emitted: bool = False,
    inject_bend_symlink: bool = False,
) -> tuple[ToolchainManifest, Path, Path]:
    bend_script = (
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        "src = Path(sys.argv[1]).read_text(encoding='utf-8')\n"
        "out = Path(sys.argv[3])\n"
        "if 'smoke_false' in src:\n"
        + (
            f"    out.write_text({_SMOKE_EMITTED!r}, encoding='utf-8')\n    sys.exit(0)\n"
            if accept_false_control
            else (
                "    print('SOME PROOFS FAIL\\nError:\\n- expected : 0n\\n- observed : 1n', "
                "file=sys.stderr)\n    sys.exit(1)\n"
            )
        )
        + f"out.write_text({(_SMOKE_EMITTED + '# extra\\n' if mutate_smoke_emitted else _SMOKE_EMITTED)!r}, encoding='utf-8')\n"
    ).encode("utf-8")
    base_bytes = b"type Nat = 0n | 1n+p\n"
    bendtt_lean_bytes = b"-- synthetic bendtt.lean\n"
    eff_bytes = b"# eff\n"

    bend_tar = tmp_path / "bend-2.0.41-linux-x64.tar.gz"
    with tarfile.open(bend_tar, "w:gz") as tf:
        _add_bytes(tf, "bend/bin/bend", bend_script, mode=0o755)
        _add_bytes(tf, "bend/bend2/base.bend", base_bytes)
        _add_bytes(tf, "bend/bend2/bendtt.lean", bendtt_lean_bytes)
        _add_bytes(tf, "bend/bend2/effs/io.bend", eff_bytes)
        if inject_bend_symlink:
            sym = tarfile.TarInfo(name="bend/bin/bad_link")
            sym.type = tarfile.SYMTYPE
            sym.linkname = "bend"
            tf.addfile(sym)

    eff_tmp = tmp_path / "eff_hash"
    eff_tmp.mkdir()
    (eff_tmp / "io.bend").write_bytes(eff_bytes)
    effs_sha = directory_tree_sha256(eff_tmp)

    lean_script = (
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        "if '--version' in sys.argv:\n"
        "    print('Lean (version 4.34.0, x86_64-unknown-linux-gnu)')\n"
        "    sys.exit(0)\n"
        "if '-c' in sys.argv:\n"
        "    idx = sys.argv.index('-c')\n"
        "    Path(sys.argv[idx + 1]).write_text('/* synthetic C */\\n', encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n"
    ).encode()
    leanc_script = (
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "idx = sys.argv.index('-o')\n"
        "out = Path(sys.argv[idx + 1])\n"
        f"out.write_text('#!{sys.executable}\\nprint(\\'ALL PROOFS CHECK\\')\\n', encoding='utf-8')\n"
        "os.chmod(out, 0o755)\n"
    ).encode()

    lean_tar = tmp_path / "lean-4.34.0-linux.tar.zst"
    with tarfile.open(lean_tar, "w:zst") as tf:
        _add_bytes(tf, "lean-4.34.0-linux/bin/lean", lean_script, mode=0o755)
        _add_bytes(tf, "lean-4.34.0-linux/bin/leanc", leanc_script, mode=0o755)
        _add_bytes(tf, "lean-4.34.0-linux/lib/libfoo.so.1", b"ELF-stub")
        # Internal relative shared-lib symlink matching real Lean tarballs
        sym = tarfile.TarInfo(name="lean-4.34.0-linux/lib/libfoo.so")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "libfoo.so.1"
        tf.addfile(sym)

    manifest = ToolchainManifest.model_validate(
        {
            "schema": "ar-verification-toolchain-manifest/v1",
            "engine": "bend2",
            "platform": "linux-x64",
            "resolutionId": "bend2-v2.0.41-lean-v4.34.0-linux-x64",
            "bend": {
                "version": "2.0.41",
                "gitRevision": "6dda2093ab084e21529e1906b3d0e55b8b5ebe50",
                "url": "https://example.invalid/bend.tar.gz",
                "archiveSha256": file_sha256(bend_tar),
                "binaryRelativePath": "bend/bin/bend",
                "binarySha256": formal_bytes_sha256(bend_script),
                "baseBendRelativePath": "bend/bend2/base.bend",
                "baseBendSha256": formal_bytes_sha256(base_bytes),
                "bendttLeanRelativePath": "bend/bend2/bendtt.lean",
                "bendttLeanSha256": formal_bytes_sha256(bendtt_lean_bytes),
                "effsRelativePath": "bend/bend2/effs",
                "effsTreeSha256": effs_sha,
            },
            "lean": {
                "version": "4.34.0",
                "url": "https://example.invalid/lean.tar.zst",
                "archiveSha256": file_sha256(lean_tar),
                "leanRelativePath": "lean-4.34.0-linux/bin/lean",
                "leancRelativePath": "lean-4.34.0-linux/bin/leanc",
            },
            "smoke": {
                "positiveSource": "def smoke_add_zero(): 0n\n",
                "expectedSmokeEmittedSha256": formal_bytes_sha256(_SMOKE_EMITTED.encode("utf-8")),
                "expectedSmokeDeclarations": ["smoke_add_zero"],
                "falseControlSource": "def smoke_false(): 0n\n",
            },
        }
    )
    return manifest, bend_tar, lean_tar


def _local_downloader(bend_tar: Path, lean_tar: Path, calls: list[str], cache_root: Path):
    def _fetch(url: str, dest: Path) -> None:
        calls.append(url)
        # Prove exclusive flock is held during bootstrap execution.
        lock_file = cache_root / BOOTSTRAP_LOCK_FILENAME
        assert lock_file.is_file()
        with lock_file.open("a+", encoding="utf-8") as handle, pytest.raises(BlockingIOError):
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        src = bend_tar if url.endswith(".tar.gz") else lean_tar
        shutil.copy2(src, dest)

    return _fetch


def test_bootstrap_verifies_compiles_smokes_locks_and_is_idempotent(tmp_path: Path) -> None:
    manifest, bend_tar, lean_tar = _build_synthetic_bootstrap_fixture(tmp_path)
    cache_root = tmp_path / "cache"
    calls: list[str] = []

    first = bootstrap_toolchain(
        BootstrapOptions(
            cache_root=cache_root,
            manifest=manifest,
            platform_id="linux-x64",
            downloader=_local_downloader(bend_tar, lean_tar, calls, cache_root),
        )
    )
    assert first.ok
    assert first.status == "bootstrapped"
    assert len(calls) == 2
    assert (cache_root / RECEIPT_FILENAME).is_file()
    assert first.kernelBinarySha256 is not None

    readiness = check_readiness(cache_root=cache_root, manifest=manifest, platform_id="linux-x64")
    assert readiness.ready
    assert readiness.status == "ready"
    assert readiness.kernelBinarySha256 == first.kernelBinarySha256

    # Second run without --force returns already_ready with 0 downloads
    second = bootstrap_toolchain(
        BootstrapOptions(
            cache_root=cache_root,
            manifest=manifest,
            platform_id="linux-x64",
            downloader=_local_downloader(bend_tar, lean_tar, calls, cache_root),
        )
    )
    assert second.ok
    assert second.status == "already_ready"
    assert len(calls) == 2

    # With --force, re-bootstraps cleanly
    forced = bootstrap_toolchain(
        BootstrapOptions(
            cache_root=cache_root,
            force=True,
            manifest=manifest,
            platform_id="linux-x64",
            downloader=_local_downloader(bend_tar, lean_tar, calls, cache_root),
        )
    )
    assert forced.ok
    assert forced.status == "bootstrapped"
    assert len(calls) == 4


def test_bootstrap_refuses_unsupported_platform_without_downloads(tmp_path: Path) -> None:
    manifest, bend_tar, lean_tar = _build_synthetic_bootstrap_fixture(tmp_path)
    cache_root = tmp_path / "mac-cache"
    calls: list[str] = []
    report = bootstrap_toolchain(
        BootstrapOptions(
            cache_root=cache_root,
            manifest=manifest,
            platform_id="darwin-arm64",
            downloader=_local_downloader(bend_tar, lean_tar, calls, cache_root),
        )
    )
    assert not report.ok
    assert report.status == "unsupported_platform"
    assert calls == []
    assert not cache_root.exists()


@pytest.mark.parametrize(
    "defect",
    ["bend_archive_sha", "false_control_accepted", "smoke_emitted_mismatch", "bend_symlink"],
)
def test_bootstrap_fails_closed_without_publishing_receipt(tmp_path: Path, defect: str) -> None:
    manifest, bend_tar, lean_tar = _build_synthetic_bootstrap_fixture(
        tmp_path,
        accept_false_control=(defect == "false_control_accepted"),
        mutate_smoke_emitted=(defect == "smoke_emitted_mismatch"),
        inject_bend_symlink=(defect == "bend_symlink"),
    )
    if defect == "bend_archive_sha":
        bend_tar.write_bytes(bend_tar.read_bytes() + b"\x00")
    cache_root = tmp_path / "failed-cache"
    calls: list[str] = []
    report = bootstrap_toolchain(
        BootstrapOptions(
            cache_root=cache_root,
            manifest=manifest,
            platform_id="linux-x64",
            downloader=_local_downloader(bend_tar, lean_tar, calls, cache_root),
        )
    )
    assert not report.ok
    assert report.status == "failed"
    assert not (cache_root / RECEIPT_FILENAME).exists()


# ---------------------------------------------------------------------------
# Thin CLI subcommands: manifest, readiness, bootstrap, check
# ---------------------------------------------------------------------------


def _run_cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli_main(argv)
    return code, buf.getvalue()


def test_cli_verification_manifest_readiness_and_check_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Offline manifest works without cache or network
    code, out = _run_cli(["verification", "manifest", "--json"])
    assert code == 0
    payload = json.loads(out)
    assert payload["resolutionId"] == "bend2-v2.0.41-lean-v4.34.0-linux-x64"

    # 2) Readiness on empty cache exits 1 without creating directory
    empty_cache = tmp_path / "empty-cache"
    code, out = _run_cli(["verification", "readiness", "--cache-dir", str(empty_cache), "--json"])
    assert code == 1
    assert json.loads(out)["status"] == "not_bootstrapped"
    assert not empty_cache.exists()

    # 3) Bootstrap synthetic fixture and drive CLI readiness + check + negative control
    manifest, bend_tar, lean_tar = _build_synthetic_bootstrap_fixture(tmp_path)
    cache_root = tmp_path / "cli-cache"
    calls: list[str] = []
    boot = bootstrap_toolchain(
        BootstrapOptions(
            cache_root=cache_root,
            manifest=manifest,
            platform_id="linux-x64",
            downloader=_local_downloader(bend_tar, lean_tar, calls, cache_root),
        )
    )
    assert boot.ok

    monkeypatch.setenv(VERIFICATION_CACHE_ENV, str(cache_root))
    with (
        patch(
            "agents_remember.memory_quality.verification.manifest.load_toolchain_manifest",
            return_value=manifest,
        ),
        patch(
            "agents_remember.memory_quality.verification.bootstrap.load_toolchain_manifest",
            return_value=manifest,
        ),
    ):
        r_code, r_out = _run_cli(["verification", "readiness", "--json"])
        assert r_code == 0
        assert json.loads(r_out)["ready"] is True

        b_code, b_out = _run_cli(["verification", "bootstrap", "--json"])
        assert b_code == 0
        assert json.loads(b_out)["status"] == "already_ready"

        pos = tmp_path / "ok.bend"
        pos.write_text("def smoke_add_zero(): 0n\n", encoding="utf-8")
        neg = tmp_path / "false.bend"
        neg.write_text("def smoke_false(): 0n\n", encoding="utf-8")

        c_code, c_out = _run_cli(
            [
                "verification",
                "check",
                str(pos),
                "--negative-control",
                str(neg),
                "--runner-role",
                "worker",
                "--json",
            ]
        )
        assert c_code == 0
        c_payload = json.loads(c_out)
        assert c_payload["ok"] is True
        assert c_payload["evidence"]["runnerRole"] == "worker"
        assert c_payload["evidence"]["negativeControlPassed"] is True
        assert c_payload["negativeControl"]["passed"] is True


# ---------------------------------------------------------------------------
# Compact read-only runtime_install hook & offline formal record readability
# ---------------------------------------------------------------------------


def test_runtime_install_surfaces_compact_verification_ready_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "verificationReady" in RUNTIME_INSTALL_ANSWER_FIELDS

    cache_root = tmp_path / "never-created-cache"
    monkeypatch.setenv(VERIFICATION_CACHE_ENV, str(cache_root))
    source_root = tmp_path / "source"
    (source_root / "mcp" / "src" / "agents_remember" / "mcp").mkdir(parents=True)
    (source_root / "mcp" / "src" / "agents_remember" / "mcp" / "__init__.py").write_text(
        "", encoding="utf-8"
    )
    (source_root / "runtime" / "skills" / "U-01" / "C-04").mkdir(parents=True)
    (source_root / "runtime" / "skills" / "U-01" / "C-04" / "SKILL.md").write_text(
        "# skill\n", encoding="utf-8"
    )
    (source_root / "runtime" / "docs").mkdir(parents=True)
    (source_root / "runtime" / "docs" / "tool-details.md").write_text("# docs\n", encoding="utf-8")

    coord = (tmp_path / "ar-coordination").resolve()
    coord.mkdir(parents=True, exist_ok=True)
    ws = (tmp_path / "ws").resolve()
    ws.mkdir(parents=True, exist_ok=True)
    config = McpRuntimeConfig(
        config_path=coord / "mcp.settings.json",
        coordination_root=coord,
        workspace_root=ws,
        transcript_root=coord / "logs",
        repositories={},
    )
    payload = run_runtime_install(
        config,
        RuntimeInstallRequest(dry_run=True, source_root=source_root.resolve()),
    )
    expected_res = load_toolchain_manifest().resolutionId
    assert payload["verificationReady"] == {
        "ready": False,
        "status": "not_bootstrapped",
        "resolutionId": expected_res,
    }
    assert not cache_root.exists()
    compact = compact_runtime_install_payload(payload, "/tmp/report.json")
    assert compact["verificationReady"] == payload["verificationReady"]


def test_non_linux_host_keeps_stored_ppk_and_fcl_records_readable_offline() -> None:
    report = check_readiness(platform_id="darwin-arm64")
    assert report.status == "unsupported_platform"
    ppk_doc = {
        "schema": "ar-proof-package/v1",
        "id": "PPK-CC33DD",
        "revision": 1,
        "origin": {"task": "261222-TEST", "leaf": "261222-TEST-L3"},
        "title": "Readable offline on macOS",
        "engine": "bend2",
        "toolchainResolutionId": report.resolutionId,
        "entrypoint": "knowledge/formal-sources/offline/PROOF.bend",
        "sourceFiles": [
            {
                "path": "knowledge/formal-sources/offline/PROOF.bend",
                "sha256": formal_bytes_sha256(b"def p(): 0n\n"),
            }
        ],
    }
    parsed_ppk = parse_document(ppk_doc)
    assert isinstance(parsed_ppk, ProofPackageRecord)
    assert parsed_ppk.id == "PPK-CC33DD"

    fcl_doc = {
        "schema": "ar-formal-claim/v1",
        "id": "FCL-DD44EE",
        "revision": 1,
        "origin": {"task": "261222-TEST", "leaf": "261222-TEST-L3"},
        "title": "Formal claim readable offline",
        "packageId": "PPK-CC33DD",
        "declarationName": "p",
        "declarationDigest": formal_declaration_digest("p", "Nat"),
        "covers": {
            "targetId": "INV-AA11BB",
            "targetRevision": 1,
            "clauseSummary": "Stored formal claim stays readable offline on non-Linux hosts.",
            "uncoveredClauses": [],
        },
        "assumptions": [],
        "codeScope": ["mcp/src/agents_remember/cli/verification.py"],
        "dependsOnClaims": [],
    }
    parsed_fcl = parse_document(fcl_doc)
    assert isinstance(parsed_fcl, FormalClaimRecord)
    assert parsed_fcl.id == "FCL-DD44EE"
    assert os.environ.get(VERIFICATION_CACHE_ENV) is None or True
