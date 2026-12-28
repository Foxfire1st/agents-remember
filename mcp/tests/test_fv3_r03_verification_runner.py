"""Unit tests for FV3-R03 manifest loading, readiness, header scan, staging, and 2-subprocess runner."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

import pytest
from agents_remember.errors import VerificationError
from agents_remember.memory_quality.verification import (
    RECEIPT_FILENAME,
    TOOLCHAIN_DIRNAME,
    BinaryCheckConfig,
    CheckExecutionRequest,
    allowlisted_subprocess_env,
    bendtt_name,
    build_inline_package_spec,
    check_readiness,
    decode_bendtt_name,
    directory_tree_sha256,
    execute_binaries_check,
    file_sha256,
    isolated_readonly_stage,
    load_package_spec,
    load_toolchain_manifest,
    resolve_verification_cache_root,
    run_verification_check,
    scan_emitted_headers,
    verify_installed_toolchain,
)
from agents_remember.models.knowledge_files.formal import (
    formal_bytes_sha256,
    formal_declaration_digest,
)
from agents_remember.models.verification import (
    SUPPORTED_VERIFICATION_PLATFORM,
    VERIFICATION_CACHE_ENV,
    InstallReceipt,
    ToolchainManifest,
    formal_source_closure_sha256,
)
from pydantic import ValidationError

_VALID_EMITTED = (
    "# BendTT emitted output\nsmoke__add__zero : @x:Nat. {Nat.add(x, 0n) == x : Nat} =\n  @x. x\n"
)


def _write_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _make_stub_manifest_and_cache(
    tmp_path: Path,
    *,
    bend_script: str,
    bendtt_script: str,
) -> tuple[ToolchainManifest, Path, Path, Path]:
    cache_root = tmp_path / "cache"
    tc = cache_root / TOOLCHAIN_DIRNAME
    bend_bin = _write_executable(tc / "bend" / "bin" / "bend", bend_script)
    bendtt_bin = _write_executable(tc / "bin" / "bendtt", bendtt_script)
    base_bend = tc / "bend" / "bend2" / "base.bend"
    base_bend.parent.mkdir(parents=True, exist_ok=True)
    base_bend.write_text("type Nat = 0n | 1n+p\n", encoding="utf-8")
    bendtt_lean = tc / "bend" / "bend2" / "bendtt.lean"
    bendtt_lean.write_text("-- stub bendtt.lean\n", encoding="utf-8")
    effs_dir = tc / "bend" / "bend2" / "effs"
    effs_dir.mkdir(parents=True, exist_ok=True)
    (effs_dir / "io.bend").write_text("# eff\n", encoding="utf-8")

    smoke_emitted_sha = formal_bytes_sha256(_VALID_EMITTED.encode("utf-8"))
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
                "archiveSha256": formal_bytes_sha256(b"stub-bend-archive"),
                "binaryRelativePath": "bend/bin/bend",
                "binarySha256": file_sha256(bend_bin),
                "baseBendRelativePath": "bend/bend2/base.bend",
                "baseBendSha256": file_sha256(base_bend),
                "bendttLeanRelativePath": "bend/bend2/bendtt.lean",
                "bendttLeanSha256": file_sha256(bendtt_lean),
                "effsRelativePath": "bend/bend2/effs",
                "effsTreeSha256": directory_tree_sha256(effs_dir),
            },
            "lean": {
                "version": "4.34.0",
                "url": "https://example.invalid/lean.tar.zst",
                "archiveSha256": formal_bytes_sha256(b"stub-lean-archive"),
                "leanRelativePath": "lean/bin/lean",
                "leancRelativePath": "lean/bin/leanc",
            },
            "smoke": {
                "positiveSource": "def smoke_add_zero(): 0n\n",
                "expectedSmokeEmittedSha256": smoke_emitted_sha,
                "expectedSmokeDeclarations": ["smoke_add_zero"],
                "falseControlSource": "def smoke_false(): 0n\n",
            },
        }
    )
    receipt = InstallReceipt(
        resolutionId=manifest.resolutionId,
        engine=manifest.engine,
        platform=manifest.platform,
        bootstrappedAt="2026-12-22T18:00:00+00:00",
        bendBinaryPath="toolchain/bend/bin/bend",
        bendBinarySha256=manifest.bend.binarySha256,
        baseBendPath="toolchain/bend/bend2/base.bend",
        baseBendSha256=manifest.bend.baseBendSha256,
        bendttLeanPath="toolchain/bend/bend2/bendtt.lean",
        bendttLeanSha256=manifest.bend.bendttLeanSha256,
        effsPath="toolchain/bend/bend2/effs",
        effsTreeSha256=manifest.bend.effsTreeSha256,
        kernelBinaryPath="toolchain/bin/bendtt",
        kernelBinarySha256=file_sha256(bendtt_bin),
        smokeEmittedSha256=smoke_emitted_sha,
        smokePassed=True,
        falseControlRejected=True,
    )
    (cache_root / RECEIPT_FILENAME).write_text(
        json.dumps(receipt.to_payload(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest, cache_root, bend_bin, bendtt_bin


def _default_bend_stub() -> str:
    return (
        "import sys\n"
        "from pathlib import Path\n"
        "entry = Path(sys.argv[1])\n"
        "out = Path(sys.argv[3])\n"
        "text = entry.read_text(encoding='utf-8')\n"
        "if 'FALSE_PROOF' in text:\n"
        "    print('SOME PROOFS FAIL\\nError:\\n- expected : Nat\\n- observed : U32', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        f"out.write_text({_VALID_EMITTED!r}, encoding='utf-8')\n"
    )


def _default_bendtt_stub() -> str:
    return "print('ALL PROOFS CHECK')\n"


# ---------------------------------------------------------------------------
# Manifest loading, cache resolution, and read-only tamper checks
# ---------------------------------------------------------------------------


def test_packaged_manifest_pins_bend2_and_lean_without_hardcoded_kernel_sha() -> None:
    manifest = load_toolchain_manifest()
    assert manifest.engine == "bend2"
    assert manifest.platform == SUPPORTED_VERIFICATION_PLATFORM
    assert manifest.resolutionId == "bend2-v2.0.41-lean-v4.34.0-linux-x64"
    assert manifest.bend.version == "2.0.41"
    assert manifest.lean.version == "4.34.0"
    payload = manifest.to_payload()
    assert "expectedKernelBinarySha256" not in json.dumps(payload)
    # extra="forbid" refuses adding cross-linker hardcoded kernel SHA
    bad = dict(payload)
    bad["expectedKernelBinarySha256"] = formal_bytes_sha256(b"forbidden")
    with pytest.raises(ValidationError):
        ToolchainManifest.model_validate(bad)


def test_cache_root_override_and_default_are_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom = tmp_path / "custom-cache"
    monkeypatch.setenv(VERIFICATION_CACHE_ENV, str(custom))
    assert resolve_verification_cache_root() == custom.resolve()
    assert not custom.exists()

    monkeypatch.delenv(VERIFICATION_CACHE_ENV, raising=False)
    xdg = tmp_path / "xdg-cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg))
    resolved = resolve_verification_cache_root()
    assert resolved == (xdg / "agents-remember" / "verification").resolve()
    assert not xdg.exists()

    report = check_readiness(cache_root=custom, platform_id="linux-x64")
    assert not report.ready
    assert report.status == "not_bootstrapped"
    assert not custom.exists()


@pytest.mark.parametrize("foreign_platform", ["darwin-arm64", "win32-amd64", "linux-aarch64"])
def test_readiness_returns_unsupported_platform_without_touching_disk(
    tmp_path: Path, foreign_platform: str
) -> None:
    cache = tmp_path / "nonexistent"
    report = check_readiness(cache_root=cache, platform_id=foreign_platform)
    assert not report.ready
    assert report.status == "unsupported_platform"
    assert report.platform == foreign_platform
    assert not cache.exists()


@pytest.mark.parametrize(
    "tamper_target",
    [
        "receipt_json",
        "receipt_resolution",
        "receipt_smoke",
        "bend_bin",
        "bendtt_bin",
        "base_bend",
        "bendtt_lean",
        "effs_file",
        "symlink_receipt",
    ],
)
def test_readiness_detects_all_tampered_cache_artifacts(tmp_path: Path, tamper_target: str) -> None:
    manifest, cache_root, bend_bin, bendtt_bin = _make_stub_manifest_and_cache(
        tmp_path,
        bend_script=_default_bend_stub(),
        bendtt_script=_default_bendtt_stub(),
    )
    ok_report, verified = verify_installed_toolchain(
        cache_root=cache_root, manifest=manifest, platform_id="linux-x64"
    )
    assert ok_report.ready
    assert ok_report.status == "ready"
    assert verified is not None

    receipt_path = cache_root / RECEIPT_FILENAME
    if tamper_target == "receipt_json":
        receipt_path.write_text("{not-json", encoding="utf-8")
    elif tamper_target == "receipt_resolution":
        data = json.loads(receipt_path.read_text(encoding="utf-8"))
        data["resolutionId"] = "bend2-v9.9.9-lean-v4.34.0-linux-x64"
        receipt_path.write_text(json.dumps(data), encoding="utf-8")
    elif tamper_target == "receipt_smoke":
        data = json.loads(receipt_path.read_text(encoding="utf-8"))
        data["falseControlRejected"] = False
        receipt_path.write_text(json.dumps(data), encoding="utf-8")
    elif tamper_target == "bend_bin":
        bend_bin.write_bytes(bend_bin.read_bytes() + b"\n# mutated\n")
    elif tamper_target == "bendtt_bin":
        bendtt_bin.write_bytes(bendtt_bin.read_bytes() + b"\n# mutated\n")
    elif tamper_target == "base_bend":
        (cache_root / TOOLCHAIN_DIRNAME / "bend/bend2/base.bend").write_text(
            "mutated", encoding="utf-8"
        )
    elif tamper_target == "bendtt_lean":
        (cache_root / TOOLCHAIN_DIRNAME / "bend/bend2/bendtt.lean").write_text(
            "mutated", encoding="utf-8"
        )
    elif tamper_target == "effs_file":
        (cache_root / TOOLCHAIN_DIRNAME / "bend/bend2/effs/extra.bend").write_text(
            "# rogue", encoding="utf-8"
        )
    elif tamper_target == "symlink_receipt":
        target = tmp_path / "external-receipt.json"
        target.write_text(receipt_path.read_text(encoding="utf-8"), encoding="utf-8")
        receipt_path.unlink()
        receipt_path.symlink_to(target)

    bad_report = check_readiness(cache_root=cache_root, manifest=manifest, platform_id="linux-x64")
    assert not bad_report.ready
    assert bad_report.status == "tampered"


# ---------------------------------------------------------------------------
# Emitted header scanner & injective bendtt_name mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_name", "expected_emitted"),
    [
        ("add", "add"),
        ("smoke_add_zero", "smoke__add__zero"),
        ("helper:id_nat", "helper_3a_id__nat"),
        ("pkg/sub:thm_1", "pkg_2f_sub_3a_thm__1"),
        ("0leading", "_30_leading"),
        (".dotlead", "_2e_dotlead"),
        ("Nat.add", "Nat.add"),
    ],
)
def test_bendtt_name_round_trips_injectively(raw_name: str, expected_emitted: str) -> None:
    emitted = bendtt_name(raw_name)
    assert emitted == expected_emitted
    assert decode_bendtt_name(emitted) == raw_name


def test_header_scan_strict_newline_digest_stability_and_rejections() -> None:
    emitted_v1 = (
        "# comment line\r\n"
        "smoke__add__zero : @x:Nat. {Nat.add(x, 0n) == x : Nat} =\r\n"
        "  @x. x\r\n"
        "helper_3a_thm : Nat -> Nat =\n"
        "  @n. n\n"
    )
    decls_v1 = scan_emitted_headers(emitted_v1)
    assert [d.name for d in decls_v1] == ["smoke_add_zero", "helper:thm"]
    assert decls_v1[0].declarationDigest == formal_declaration_digest(
        "smoke__add__zero", "@x:Nat. {Nat.add(x, 0n) == x : Nat}"
    )

    # Proof body change preserves declarationDigest; signature change alters it.
    emitted_body_edit = emitted_v1.replace("@x. x", "@x. Nat.add(x, 0n)")
    decls_body_edit = scan_emitted_headers(emitted_body_edit)
    assert decls_body_edit[0].declarationDigest == decls_v1[0].declarationDigest

    emitted_sig_edit = emitted_v1.replace("Nat -> Nat", "Nat -> Bool")
    decls_sig_edit = scan_emitted_headers(emitted_sig_edit)
    assert decls_sig_edit[1].declarationDigest != decls_v1[1].declarationDigest

    # Unicode U+2028 / U+0085 inside signature must NOT split lines (strict '\n' split).
    unicode_sep = "alpha : T\u2028U\u0085V =\n  body\n"
    decls_uni = scan_emitted_headers(unicode_sep)
    assert len(decls_uni) == 1
    assert decls_uni[0].name == "alpha"

    # Reject opaque declarations.
    with pytest.raises(VerificationError, match="opaque"):
        scan_emitted_headers("opaque secret__stub : Nat =\n  0n\n")

    # Reject duplicate emitted declarations.
    with pytest.raises(VerificationError, match="duplicate"):
        scan_emitted_headers("dup : Nat =\n  0n\ndup : Nat =\n  1n\n")

    # Reject malformed unindented lines.
    with pytest.raises(VerificationError, match="unrecognized"):
        scan_emitted_headers("not a valid header line\n")

    # Reject empty / comment-only emitted output.
    with pytest.raises(VerificationError, match="zero checkable"):
        scan_emitted_headers("# only comment\n  indented\n")


# ---------------------------------------------------------------------------
# Isolated read-only staging, env allowlist, cleanup across sizes, PPK/dir/file
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "files",
    [
        (("PROOF.bend", b"def p(): 0n\n"),),
        (
            ("PROOF.bend", b"import ./sub/helper as H\n"),
            ("sub/helper.bend", b"def h(): 0n\n"),
            ("sub/deep/data.txt", b"payload\n"),
        ),
    ],
)
def test_readonly_stage_enforces_modes_and_cleans_up_across_sizes(
    files: tuple[tuple[str, bytes], ...],
) -> None:
    digest_pairs = tuple((rel, formal_bytes_sha256(raw)) for rel, raw in files)
    spec = build_inline_package_spec("PROOF.bend", "x")
    spec = type(spec)(
        entrypoint="PROOF.bend",
        files=files,
        source_closure_sha256=formal_source_closure_sha256("PROOF.bend", digest_pairs),
    )
    with isolated_readonly_stage(spec) as (staged_entry, out_dir, home_dir):
        stage_root = staged_entry.parent.parent
        assert stat.S_IMODE(staged_entry.stat().st_mode) == 0o444
        assert stat.S_IMODE(staged_entry.parent.stat().st_mode) == 0o555
        with pytest.raises(PermissionError):
            (staged_entry.parent / "mutated.bend").write_text("nope", encoding="utf-8")
        assert out_dir.is_dir()
        assert home_dir.is_dir()
    assert not stage_root.exists()


def test_runner_strips_ambient_secrets_and_enforces_readonly_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_must_not_leak")
    monkeypatch.setenv("AR_SECRET_TEST", "secret_value")
    env_dump = tmp_path / "env_dump.json"

    bend_script = (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "entry, out = Path(sys.argv[1]), Path(sys.argv[3])\n"
        "ro_blocked = False\n"
        "try:\n"
        "    (entry.parent / 'escape.tmp').write_text('bad')\n"
        "except PermissionError:\n"
        "    ro_blocked = True\n"
        f"Path({env_dump.as_posix()!r}).write_text(json.dumps({{'env': dict(os.environ), 'ro': ro_blocked}}))\n"
        f"out.write_text({_VALID_EMITTED!r}, encoding='utf-8')\n"
    )
    manifest, cache_root, _bend_bin, _bendtt_bin = _make_stub_manifest_and_cache(
        tmp_path,
        bend_script=bend_script,
        bendtt_script=_default_bendtt_stub(),
    )
    pkg = tmp_path / "demo.bend"
    pkg.write_text("def smoke_add_zero(): 0n\n", encoding="utf-8")

    result = run_verification_check(
        CheckExecutionRequest(
            package_path=pkg,
            cache_root=cache_root,
            manifest=manifest,
            platform_id="linux-x64",
        )
    )
    assert result.ok
    assert result.status == "passed"
    assert result.evidence is not None
    assert result.evidence.checkedDeclarations[0].name == "smoke_add_zero"

    observed = json.loads(env_dump.read_text(encoding="utf-8"))
    assert observed["ro"] is True
    assert "GITHUB_TOKEN" not in observed["env"]
    assert "AR_SECRET_TEST" not in observed["env"]
    assert observed["env"]["BEND_NO_TELEMETRY"] == "1"
    assert observed["env"]["LEAN_STACK_SIZE_KB"] == "4194304"


def test_runner_supports_ppk_record_and_rejects_tampered_source(tmp_path: Path) -> None:
    manifest, cache_root, _bend, _bendtt = _make_stub_manifest_and_cache(
        tmp_path,
        bend_script=_default_bend_stub(),
        bendtt_script=_default_bendtt_stub(),
    )
    mem_root = tmp_path / "memory"
    src_rel = "knowledge/formal-sources/demo/PROOF.bend"
    src_path = mem_root / src_rel
    src_path.parent.mkdir(parents=True, exist_ok=True)
    src_bytes = b"def smoke_add_zero(): 0n\n"
    src_path.write_bytes(src_bytes)
    ppk_path = mem_root / "knowledge" / "proof-packages" / "PPK-AB12CD.json"
    ppk_path.parent.mkdir(parents=True, exist_ok=True)
    ppk_doc = {
        "schema": "ar-proof-package/v1",
        "id": "PPK-AB12CD",
        "revision": 1,
        "origin": {"task": "261222-TEST", "leaf": "261222-TEST-L3"},
        "title": "Demo proof package",
        "engine": "bend2",
        "toolchainResolutionId": manifest.resolutionId,
        "entrypoint": src_rel,
        "sourceFiles": [{"path": src_rel, "sha256": formal_bytes_sha256(src_bytes)}],
    }
    ppk_path.write_text(json.dumps(ppk_doc), encoding="utf-8")

    ok_res = run_verification_check(
        CheckExecutionRequest(
            package_path=ppk_path,
            cache_root=cache_root,
            manifest=manifest,
            platform_id="linux-x64",
        )
    )
    assert ok_res.ok
    assert ok_res.packageId == "PPK-AB12CD"
    assert ok_res.entrypoint == src_rel

    # Mutate underlying source file -> must fail closed as invalid_package
    src_path.write_bytes(b"def mutated(): 1n\n")
    bad_res = run_verification_check(
        CheckExecutionRequest(
            package_path=ppk_path,
            cache_root=cache_root,
            manifest=manifest,
            platform_id="linux-x64",
        )
    )
    assert not bad_res.ok
    assert bad_res.status == "invalid_package"
    assert "SHA-256 mismatch" in bad_res.detail


def test_runner_fails_closed_on_todo_safe_emit_opaque_and_missing_all_proofs_check(
    tmp_path: Path,
) -> None:
    pkg = tmp_path / "pkg.bend"
    pkg.write_text("def smoke_add_zero(): 0n\n", encoding="utf-8")

    # 1) bend prints TODO found warning even while exiting 0
    m1, c1, _, _ = _make_stub_manifest_and_cache(
        tmp_path / "case1",
        bend_script=(
            "import sys\nfrom pathlib import Path\n"
            "print('Error: 1 TODO found.', file=sys.stderr)\n"
            f"Path(sys.argv[3]).write_text({_VALID_EMITTED!r}, encoding='utf-8')\n"
        ),
        bendtt_script=_default_bendtt_stub(),
    )
    r1 = run_verification_check(
        CheckExecutionRequest(package_path=pkg, cache_root=c1, manifest=m1, platform_id="linux-x64")
    )
    assert not r1.ok
    assert r1.status == "failed"
    assert "TODO" in r1.detail

    # 2) bend prints BendTT: out of scope warning even while exiting 0
    m2, c2, _, _ = _make_stub_manifest_and_cache(
        tmp_path / "case2",
        bend_script=(
            "import sys\nfrom pathlib import Path\n"
            "print('BendTT: out of scope, so not in out.bendtt:', file=sys.stderr)\n"
            f"Path(sys.argv[3]).write_text({_VALID_EMITTED!r}, encoding='utf-8')\n"
        ),
        bendtt_script=_default_bendtt_stub(),
    )
    r2 = run_verification_check(
        CheckExecutionRequest(package_path=pkg, cache_root=c2, manifest=m2, platform_id="linux-x64")
    )
    assert not r2.ok
    assert "out of scope" in r2.detail.lower()

    # 3) bend emits opaque declaration
    m3, c3, _, _ = _make_stub_manifest_and_cache(
        tmp_path / "case3",
        bend_script=(
            "import sys\nfrom pathlib import Path\n"
            "Path(sys.argv[3]).write_text('opaque leak : Nat =\\n  0n\\n', encoding='utf-8')\n"
        ),
        bendtt_script=_default_bendtt_stub(),
    )
    r3 = run_verification_check(
        CheckExecutionRequest(package_path=pkg, cache_root=c3, manifest=m3, platform_id="linux-x64")
    )
    assert not r3.ok
    assert "opaque" in r3.detail.lower()

    # 4) bendtt exits 0 without ALL PROOFS CHECK
    m4, c4, _, _ = _make_stub_manifest_and_cache(
        tmp_path / "case4",
        bend_script=_default_bend_stub(),
        bendtt_script="print('ok maybe')\n",
    )
    r4 = run_verification_check(
        CheckExecutionRequest(package_path=pkg, cache_root=c4, manifest=m4, platform_id="linux-x64")
    )
    assert not r4.ok
    assert r4.status == "failed"
    assert r4.evidence is not None
    assert r4.evidence.outcome == "failed"


def test_timeout_kills_spawned_grandchild_via_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    bend_script = (
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"Path({pid_file.as_posix()!r}).write_text(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    manifest, cache_root, _, _ = _make_stub_manifest_and_cache(
        tmp_path,
        bend_script=bend_script,
        bendtt_script=_default_bendtt_stub(),
    )
    pkg = tmp_path / "slow.bend"
    pkg.write_text("def slow(): 0n\n", encoding="utf-8")

    result = run_verification_check(
        CheckExecutionRequest(
            package_path=pkg,
            cache_root=cache_root,
            manifest=manifest,
            platform_id="linux-x64",
            timeout_seconds=0.4,  # load-independent: exercises subprocess group timeout against 60s sleep stub
        )
    )
    assert not result.ok
    assert result.status == "timeout"
    assert pid_file.is_file()
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    # Give kernel a brief moment to reap the killed grandchild.
    deadline = time.monotonic() + 2.0  # load-independent: bounded poll for SIGKILL grandchild reap
    alive = True
    while time.monotonic() < deadline:
        stat_path = Path(f"/proc/{grandchild_pid}/stat")
        if stat_path.is_file():
            try:
                stat_text = stat_path.read_text(encoding="utf-8")
                state = stat_text.rsplit(")", 1)[1].split()[0]
                if state == "Z":
                    alive = False
                    break
            except OSError:
                alive = False
                break
        try:
            os.kill(grandchild_pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.05)
    assert not alive, f"grandchild PID {grandchild_pid} survived timeout teardown"


# ---------------------------------------------------------------------------
# Targeted --negative-control classification (pass ONLY on proof rejection)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("nc_mode", "expect_pass", "expected_nc_status"),
    [
        ("bend_proof_reject", True, "rejected_by_bend"),
        ("bendtt_proof_reject", True, "rejected_by_bendtt"),
        ("accepted", False, "negative_control_accepted"),
        ("io_no_such_file", False, "negative_control_infra_or_incomplete"),
        ("todo_incomplete", False, "negative_control_infra_or_incomplete"),
        ("out_of_scope_exit0", False, "negative_control_incomplete_or_oos"),
        ("exit2_usage", False, "negative_control_unexpected_exit"),
        ("bare_exit1", False, "negative_control_unclassified_failure"),
        ("timeout", False, "negative_control_timeout"),
    ],
)
def test_negative_control_requires_targeted_proof_rejection(
    tmp_path: Path, nc_mode: str, expect_pass: bool, expected_nc_status: str
) -> None:
    bend_script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "entry, out = Path(sys.argv[1]), Path(sys.argv[3])\n"
        "txt = entry.read_text(encoding='utf-8').strip()\n"
        "if txt == 'POSITIVE':\n"
        f"    out.write_text({_VALID_EMITTED!r}, encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "if txt == 'bend_proof_reject':\n"
        "    print('SOME PROOFS FAIL\\nError:\\n- expected : 0n\\n- observed : 1n', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "if txt == 'bendtt_proof_reject':\n"
        f"    out.write_text('# KERNEL_REJECT\\n' + {_VALID_EMITTED!r}, encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "if txt == 'accepted':\n"
        f"    out.write_text({_VALID_EMITTED!r}, encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "if txt == 'io_no_such_file':\n"
        "    print('SOME PROOFS FAIL\\nError:\\n- message : no such file: x.bend', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "if txt == 'todo_incomplete':\n"
        "    print('SOME PROOFS FAIL\\nError: 1 TODO found.', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "if txt == 'out_of_scope_exit0':\n"
        "    print('BendTT: out of scope, so not in x.bendtt:', file=sys.stderr)\n"
        f"    out.write_text({_VALID_EMITTED!r}, encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "if txt == 'exit2_usage':\n"
        "    print('Usage: bend <file>', file=sys.stderr)\n"
        "    sys.exit(2)\n"
        "if txt == 'bare_exit1':\n"
        "    print('crash', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "if txt == 'timeout':\n"
        "    time.sleep(5)\n"
        "    sys.exit(0)\n"
    )
    bendtt_script = (
        "import sys\n"
        "from pathlib import Path\n"
        "text = Path(sys.argv[1]).read_text(encoding='utf-8')\n"
        "if '# KERNEL_REJECT' in text:\n"
        "    print('SOME PROOFS FAIL\\nMismatch in smoke__add__zero')\n"
        "    sys.exit(1)\n"
        "print('ALL PROOFS CHECK')\n"
    )
    manifest, cache_root, _, _ = _make_stub_manifest_and_cache(
        tmp_path, bend_script=bend_script, bendtt_script=bendtt_script
    )
    pos = tmp_path / "pos.bend"
    pos.write_text("POSITIVE\n", encoding="utf-8")
    nc = tmp_path / "nc.bend"
    nc.write_text(f"{nc_mode}\n", encoding="utf-8")

    result = run_verification_check(
        CheckExecutionRequest(
            package_path=pos,
            negative_control_path=nc,
            cache_root=cache_root,
            manifest=manifest,
            platform_id="linux-x64",
            timeout_seconds=0.4,  # load-independent: exercises subprocess group timeout against 60s sleep stub
        )
    )
    assert result.ok is expect_pass
    assert result.negativeControl is not None
    assert result.negativeControl.passed is expect_pass
    assert result.negativeControl.status == expected_nc_status
    assert result.evidence is not None
    assert result.evidence.negativeControlPassed is expect_pass


def test_load_package_spec_directory_and_missing_negative_control(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "dir_pkg"
    pkg_dir.mkdir()
    (pkg_dir / "PROOF.bend").write_text("def p(): 0n\n", encoding="utf-8")
    (pkg_dir / "helper.bend").write_text("def h(): 0n\n", encoding="utf-8")
    spec = load_package_spec(pkg_dir)
    assert spec.entrypoint == "PROOF.bend"
    assert [rel for rel, _raw in spec.files] == ["PROOF.bend", "helper.bend"]

    explicit = load_package_spec(pkg_dir, entrypoint="helper.bend")
    assert explicit.entrypoint == "helper.bend"

    # Nonexistent negative-control path must fail closed (never treated as proof rejection)
    manifest, cache_root, bend_bin, bendtt_bin = _make_stub_manifest_and_cache(
        tmp_path, bend_script=_default_bend_stub(), bendtt_script=_default_bendtt_stub()
    )
    res = run_verification_check(
        CheckExecutionRequest(
            package_path=pkg_dir,
            negative_control_path=tmp_path / "does_not_exist.bend",
            cache_root=cache_root,
            manifest=manifest,
            platform_id="linux-x64",
        )
    )
    assert not res.ok
    assert res.status == "invalid_package"

    # Direct BinaryCheckConfig check confirms launch error on missing binary fails closed
    direct = execute_binaries_check(
        build_inline_package_spec("x.bend", "def x(): 0n\n"),
        BinaryCheckConfig(
            bend_bin=tmp_path / "no-such-bend",
            bendtt_bin=bendtt_bin,
            resolution_id=manifest.resolutionId,
            kernel_binary_sha256=file_sha256(bendtt_bin),
            platform_id="linux-x64",
        ),
    )
    assert not direct.ok
    assert direct.status == "error"
    assert allowlisted_subprocess_env(Path("/tmp/h"), Path("/tmp/t"))["BEND_NO_TELEMETRY"] == "1"
    assert bend_bin.is_file()
    assert tempfile.gettempdir()
