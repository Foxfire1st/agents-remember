"""Unit tests for dirfd-hardened zero-window atomic writer, locks, and chmod-free reads."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from _user_settings_guard import user_settings_path_for_write
from agents_remember.application.settings.dirfd_writer import atomic_write_user_settings
from agents_remember.application.settings.errors import SettingsServiceError
from agents_remember.application.settings.locks import settings_lock_path, settings_write_lock
from agents_remember.application.settings.service import (
    get_settings_state,
    validate_settings_patch,
)
from agents_remember.kernel.primitives.runtime_config import DashboardSettings, McpRuntimeConfig
from agents_remember.mcp import SERVER_VERSION
from agents_remember.mcp.tools.core import server_info_payload
from agents_remember.mcp.tools.role_agents import user_settings_init_payload
from agents_remember.models.settings.ports import CatalogSnapshot, HostLiveness
from agents_remember.models.settings.requests import (
    SettingsPatchOperationDTO,
    SettingsValidateRequestDTO,
)
from agents_remember.serving.build_info import ServingBuild
from agents_remember_test_support.testing.waits import HANG_GUARD_SECONDS


class _StubHostAdapter:
    def check_liveness(self, config: McpRuntimeConfig) -> HostLiveness:
        del config
        return HostLiveness(online=True, server_id="srv-1")

    def read_catalog(
        self,
        config: McpRuntimeConfig,
        *,
        saved_only: bool = False,
        refresh: bool = False,
    ) -> CatalogSnapshot:
        del config, saved_only, refresh
        return CatalogSnapshot(
            agents=(
                {
                    "id": "codex",
                    "label": "Codex",
                    "modelsKnown": True,
                    "modesKnown": True,
                    "models": [
                        {
                            "id": "gpt-5",
                            "label": "GPT-5",
                            "efforts": [{"id": "high", "label": "High"}],
                            "discovery": {"efforts": {"source": "fresh"}},
                        }
                    ],
                    "modes": [{"id": "auto", "label": "Auto"}],
                },
            ),
            discovery={"source": "fresh", "readAt": "2026-12-31T00:00:00Z"},
            origin="paseo:stub",
            host_online=True,
        )

    def read_model_options(
        self, config: McpRuntimeConfig, agent_id: str, model_id: str
    ) -> dict[str, Any] | None:
        del config, agent_id, model_id
        return None

    def read_role_profiles(
        self, config: McpRuntimeConfig
    ) -> tuple[tuple[dict[str, Any], ...], str | None]:
        del config
        return (), None


@pytest.fixture(autouse=True)
def _isolated_state_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", (tmp_path / "xdg-state").as_posix())


def _config(tmp_path: Path) -> McpRuntimeConfig:
    coord = tmp_path / "coordination"
    coord.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "mcp" / "agents-remember-settings.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "coordinationRoot": coord.as_posix(),
                "workspaceRoot": (tmp_path / "projects").as_posix(),
                "dashboard": {"autoStart": False, "port": 9123},
            }
        ),
        encoding="utf-8",
    )
    return McpRuntimeConfig(
        config_path=cfg_path,
        coordination_root=coord,
        workspace_root=tmp_path / "projects",
        transcript_root=tmp_path / "transcripts",
        dashboard=DashboardSettings(auto_start=False, port=9123),
    )


def _create_closed_settings(path: Path, payload: dict[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    path.write_bytes(raw)
    os.chmod(path, 0o444)
    os.chmod(path.parent, 0o555)
    return hashlib.sha256(raw).hexdigest()


def _unlock_if_exists(folder: Path) -> None:
    if folder.exists() and not folder.is_symlink():
        os.chmod(folder, 0o700)
        for child in folder.iterdir():
            if child.is_file() and not child.is_symlink():
                os.chmod(child, 0o600)


def test_dirfd_writer_updates_closed_file_with_zero_chmod_on_existing_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = user_settings_path_for_write()
    etag = _create_closed_settings(
        target, {"orchestration": {"roles": {"worker": {"harness": "codex"}}}}
    )
    chmod_calls: list[tuple[Any, int]] = []
    fchmod_modes: list[int] = []
    real_chmod = os.chmod
    real_fchmod = os.fchmod

    def spy_chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        chmod_calls.append((path, mode))
        real_chmod(path, mode, *args, **kwargs)

    def spy_fchmod(fd: int, mode: int) -> None:
        fchmod_modes.append(mode)
        real_fchmod(fd, mode)

    monkeypatch.setattr(os, "chmod", spy_chmod)
    monkeypatch.setattr(os, "fchmod", spy_fchmod)
    updated_bytes = b'{\n  "orchestration": {\n    "roleMessageLimit": 1500\n  }\n}\n'
    try:
        outcome = atomic_write_user_settings(
            target,
            expected_etag=etag,
            prepare_candidate=lambda _doc, _ex, _et: updated_bytes,
        )
        assert chmod_calls == [], f"existing settings.json must never be chmod'd: {chmod_calls}"
        assert fchmod_modes == [0o755, 0o444, 0o555]
        assert outcome.new_etag == hashlib.sha256(updated_bytes).hexdigest()
        assert outcome.durability_warning is None
        assert outcome.protection_restore_error is None
        assert stat.S_IMODE(target.parent.stat().st_mode) == 0o555
        assert stat.S_IMODE(target.stat().st_mode) == 0o444
        assert target.read_bytes() == updated_bytes
        assert list(target.parent.glob(".settings.json.tmp.*")) == []
    finally:
        monkeypatch.undo()
        _unlock_if_exists(target.parent)


def test_dirfd_writer_unlinks_temp_before_relocking_on_replace_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = user_settings_path_for_write()
    etag = _create_closed_settings(target, {"orchestration": {"roleMessageLimit": 1000}})
    before_bytes = target.read_bytes()
    before_inode = target.stat().st_ino
    events: list[str] = []
    real_unlink = os.unlink
    real_fchmod = os.fchmod

    def failing_replace(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("simulated replace failure")

    def tracked_unlink(path: Any, *args: Any, **kwargs: Any) -> None:
        events.append("unlink")
        real_unlink(path, *args, **kwargs)

    def tracked_fchmod(fd: int, mode: int) -> None:
        if mode == 0o555:
            events.append("relock")
        real_fchmod(fd, mode)

    monkeypatch.setattr(os, "replace", failing_replace)
    monkeypatch.setattr(os, "unlink", tracked_unlink)
    monkeypatch.setattr(os, "fchmod", tracked_fchmod)
    try:
        with pytest.raises(OSError, match="simulated replace failure"):
            atomic_write_user_settings(
                target,
                expected_etag=etag,
                prepare_candidate=lambda _doc, _ex, _et: b'{"orchestration": {}}\n',
            )
        assert events == ["unlink", "relock"]
        assert stat.S_IMODE(target.parent.stat().st_mode) == 0o555
        assert target.read_bytes() == before_bytes
        assert target.stat().st_ino == before_inode
        assert list(target.parent.glob(".settings.json.tmp.*")) == []
    finally:
        monkeypatch.undo()
        _unlock_if_exists(target.parent)


def test_dirfd_writer_reports_protection_restore_error_without_hiding_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = user_settings_path_for_write()
    etag = _create_closed_settings(target, {"orchestration": {"roleMessageLimit": 1000}})
    real_fchmod = os.fchmod

    def fail_relock(fd: int, mode: int) -> None:
        if mode == 0o555:
            raise OSError("simulated relock failure")
        real_fchmod(fd, mode)

    monkeypatch.setattr(os, "fchmod", fail_relock)
    new_bytes = b'{"orchestration": {"roleMessageLimit": 2000}}\n'
    try:
        outcome = atomic_write_user_settings(
            target,
            expected_etag=etag,
            prepare_candidate=lambda _doc, _ex, _et: new_bytes,
        )
        assert outcome.new_etag == hashlib.sha256(new_bytes).hexdigest()
        assert target.read_bytes() == new_bytes
        assert outcome.protection_restore_error is not None
        assert outcome.protection_restore_error.current_mode == "0755"
        assert outcome.protection_restore_error.expected_mode == "0555"
        assert "chmod" in outcome.protection_restore_error.close_command
    finally:
        monkeypatch.undo()
        _unlock_if_exists(target.parent)


def test_dirfd_writer_refuses_non_owner_symlink_non_regular_and_corrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = user_settings_path_for_write()

    # 1. Symlinked directory refused.
    real_dir = tmp_path / "other-dir"
    real_dir.mkdir()
    target.parent.parent.mkdir(parents=True, exist_ok=True)
    target.parent.symlink_to(real_dir)
    with pytest.raises(SettingsServiceError) as sym_dir:
        atomic_write_user_settings(target, expected_etag=None, prepare_candidate=lambda *_: b"{}\n")
    assert sym_dir.value.status_code == 403
    assert sym_dir.value.code == "settings-symlink-refused"
    target.parent.unlink()

    # 2. Symlinked settings.json refused without touching link target.
    target.parent.mkdir(parents=True, exist_ok=True)
    victim = tmp_path / "victim.json"
    victim.write_text('{"victim": true}', encoding="utf-8")
    target.symlink_to(victim)
    with pytest.raises(SettingsServiceError) as sym_file:
        atomic_write_user_settings(target, expected_etag=None, prepare_candidate=lambda *_: b"{}\n")
    assert sym_file.value.status_code == 403
    assert sym_file.value.code == "settings-symlink-refused"
    assert victim.read_text(encoding="utf-8") == '{"victim": true}'
    target.unlink()

    # 3. Non-regular target (directory named settings.json) refused.
    target.mkdir()
    with pytest.raises(SettingsServiceError) as non_reg:
        atomic_write_user_settings(target, expected_etag=None, prepare_candidate=lambda *_: b"{}\n")
    assert non_reg.value.status_code == 403
    assert non_reg.value.code == "settings-not-regular-file"
    target.rmdir()

    # 4. Corrupt existing JSON refused without clobbering bytes.
    target.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(SettingsServiceError) as corrupt:
        atomic_write_user_settings(
            target,
            expected_etag=hashlib.sha256(b"{corrupt json").hexdigest(),
            prepare_candidate=lambda *_: b"{}\n",
        )
    assert corrupt.value.status_code == 409
    assert corrupt.value.code == "settings-corrupt"
    assert target.read_text(encoding="utf-8") == "{corrupt json"

    # 5. Non-owner directory refused even when filesystem permits open.
    real_fstat = os.fstat
    with monkeypatch.context() as mp:
        mp.setattr(
            os,
            "fstat",
            lambda fd: SimpleNamespace(
                st_mode=real_fstat(fd).st_mode,
                st_uid=os.geteuid() + 1,
            ),
        )
        with pytest.raises(SettingsServiceError) as non_owner:
            atomic_write_user_settings(
                target, expected_etag=None, prepare_candidate=lambda *_: b"{}\n"
            )
    assert non_owner.value.status_code == 403
    assert non_owner.value.code == "settings-not-owned"

    # 6. Non-owner target file refused even inside owned directory.
    real_lstat = os.lstat
    with monkeypatch.context() as mp:

        def foreign_file_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
            st = real_lstat(path, *args, **kwargs)
            if kwargs.get("dir_fd") is not None:
                return SimpleNamespace(st_mode=st.st_mode, st_uid=os.geteuid() + 1)
            return st

        mp.setattr(os, "lstat", foreign_file_lstat)
        with pytest.raises(SettingsServiceError) as non_owner_file:
            atomic_write_user_settings(
                target, expected_etag=None, prepare_candidate=lambda *_: b"{}\n"
            )
    assert non_owner_file.value.status_code == 403
    assert non_owner_file.value.code == "settings-not-owned"


def test_dirfd_writer_absent_creation_no_clobber_and_unwritable_ancestor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = user_settings_path_for_write()
    payload = b'{"orchestration": {"roleMessageLimit": 900}}\n'

    # 1. Absent file inside closed 0o555 dir -> created at 0o444, dir restored to 0o555.
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o555)
    try:
        outcome = atomic_write_user_settings(
            target, expected_etag=None, prepare_candidate=lambda *_: payload
        )
        assert outcome.new_etag == hashlib.sha256(payload).hexdigest()
        assert stat.S_IMODE(target.parent.stat().st_mode) == 0o555
        assert stat.S_IMODE(target.stat().st_mode) == 0o444
    finally:
        _unlock_if_exists(target.parent)
    target.unlink()

    # 2. Absent file inside open 0o700 dir -> created at 0o600.
    os.chmod(target.parent, 0o700)
    atomic_write_user_settings(target, expected_etag=None, prepare_candidate=lambda *_: payload)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    target.unlink()

    # 3. Concurrent file appearance caught by os.link no-clobber -> 409.
    real_link = os.link

    def race_link(*_args: Any, **_kwargs: Any) -> None:
        raise FileExistsError("concurrently appeared")

    monkeypatch.setattr(os, "link", race_link)
    with pytest.raises(SettingsServiceError) as raced:
        atomic_write_user_settings(target, expected_etag=None, prepare_candidate=lambda *_: payload)
    assert raced.value.status_code == 409
    assert raced.value.code == "settings-modified-externally"
    assert list(target.parent.glob(".settings.json.tmp.*")) == []
    monkeypatch.setattr(os, "link", real_link)

    # 4. Absent folder inside unwritable ancestor refuses without chmod'ing ancestor.
    target.parent.rmdir()
    ancestor = target.parent.parent
    os.chmod(ancestor, 0o555)
    try:
        with pytest.raises(SettingsServiceError) as unwritable:
            atomic_write_user_settings(
                target, expected_etag=None, prepare_candidate=lambda *_: payload
            )
        assert unwritable.value.status_code == 403
        assert unwritable.value.code == "settings-parent-not-writable"
        assert stat.S_IMODE(ancestor.stat().st_mode) == 0o555
    finally:
        os.chmod(ancestor, 0o700)

    # 5. Absent folder inside writable owned ancestor creates 0o700 dir + 0o600 file.
    atomic_write_user_settings(target, expected_etag=None, prepare_candidate=lambda *_: payload)
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    # 6. Stale expected_etag refuses 409 with currentEtag.
    with pytest.raises(SettingsServiceError) as stale:
        atomic_write_user_settings(
            target, expected_etag="deadbeef", prepare_candidate=lambda *_: payload
        )
    assert stale.value.status_code == 409
    assert stale.value.code == "settings-modified-externally"
    assert stale.value.payload["currentEtag"] == hashlib.sha256(payload).hexdigest()


def test_external_settings_lock_lives_in_state_home_and_serializes_threads() -> None:
    target = user_settings_path_for_write()
    lock_file = settings_lock_path(target)
    assert lock_file.parent.name == "locks"
    assert target.parent not in lock_file.parents

    order: list[str] = []
    entered = threading.Event()
    contending = threading.Event()
    release = threading.Event()
    second_entered = threading.Event()

    def holder() -> None:
        with settings_write_lock(target) as path:
            assert path == lock_file
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            order.append("first-enter")
            entered.set()
            assert release.wait(HANG_GUARD_SECONDS)
            order.append("first-exit")

    def waiter() -> None:
        assert entered.wait(HANG_GUARD_SECONDS)
        contending.set()
        with settings_write_lock(target):
            second_entered.set()
            order.append("second-enter")

    first = threading.Thread(target=holder)
    second = threading.Thread(target=waiter)
    first.start()
    second.start()
    try:
        assert entered.wait(HANG_GUARD_SECONDS)
        probe_fd = os.open(lock_file, os.O_RDWR | os.O_CLOEXEC)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe_fd)
        assert contending.wait(HANG_GUARD_SECONDS)
        assert not second_entered.is_set()
    finally:
        release.set()
        first.join(HANG_GUARD_SECONDS)
        second.join(HANG_GUARD_SECONDS)
    assert not first.is_alive()
    assert not second.is_alive()
    assert order == ["first-enter", "first-exit", "second-enter"]


def test_read_only_surfaces_are_chmod_free_and_legacy_location_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    target = user_settings_path_for_write()
    etag = _create_closed_settings(
        target, {"orchestration": {"roles": {"worker": {"harness": "codex", "model": "gpt-5"}}}}
    )
    before = target.read_bytes()
    chmod_calls: list[Any] = []
    monkeypatch.setattr(os, "chmod", lambda *a, **k: chmod_calls.append(("chmod", a)))
    monkeypatch.setattr(os, "fchmod", lambda *a, **k: chmod_calls.append(("fchmod", a)))

    try:
        adapter = _StubHostAdapter()
        state = get_settings_state(config, adapter)
        assert state.file_exists is True
        assert state.etag == etag
        assert state.protection.file_open is False
        assert state.protection.folder_open is False

        preview = validate_settings_patch(
            config,
            adapter,
            SettingsValidateRequestDTO(
                expectedEtag=etag,
                operations=[
                    SettingsPatchOperationDTO(
                        op="set",
                        path=["orchestration", "roleMessageLimit"],
                        value=1200,
                    )
                ],
            ),
        )
        assert preview.valid is True

        init_reply = user_settings_init_payload(
            config, harness="codex", roles=None, dry_run=False, target="role-settings"
        )
        assert init_reply["state"] == "already-initialized"

        build = ServingBuild(
            version=SERVER_VERSION,
            commit="abc1234",
            booted_at="2026-12-31T00:00:00Z",
            source_digest="sha256:" + "b" * 64,
            python_executable="/runtime/bin/python",
            package_root="/runtime/agents_remember",
        )
        info = server_info_payload(config, build.payload())
        assert info["ok"] is True
        assert chmod_calls == []
        assert target.read_bytes() == before

        # Legacy <coordinationRoot>/system/settings.json is refused on read and validate.
        legacy = config.coordination_root / "system" / "settings.json"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text('{"legacy": true}', encoding="utf-8")
        with pytest.raises(SettingsServiceError) as legacy_state:
            get_settings_state(config, adapter)
        assert legacy_state.value.status_code == 409
        assert legacy_state.value.code == "settings-location-upgrade-required"

        with pytest.raises(SettingsServiceError) as legacy_val:
            validate_settings_patch(
                config,
                adapter,
                SettingsValidateRequestDTO(expectedEtag=etag, operations=[]),
            )
        assert legacy_val.value.status_code == 409
        assert legacy_val.value.code == "settings-location-upgrade-required"
    finally:
        monkeypatch.undo()
        _unlock_if_exists(target.parent)
