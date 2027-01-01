"""Dirfd-hardened zero-window atomic writer for user settings.

On existing files, the writer never calls ``chmod`` on ``settings.json`` (0 ms writable-file
window): it transiently adds owner write permission (``u+w``) on the pinned owner-verified
directory descriptor only, stages a private pre-moded ``fsync``'d temp file inside ``dirfd``,
publishes atomically via ``os.replace``, unlinks any leftover temp file before restoring the
directory mode, and surfaces any post-publication restore failure explicitly without masking
the completed save.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import secrets
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.application.settings.errors import SettingsServiceError
from agents_remember.application.settings.readonly_reader import (
    parse_settings_json_object,
    read_regular_bytes_in_dirfd,
)
from agents_remember.install.runtime import user_settings_protection_report
from agents_remember.models.settings.responses import ProtectionRestoreErrorDTO

type CandidatePreparer = Callable[[dict[str, Any], bool, str | None], bytes]


@dataclass(frozen=True, slots=True)
class _PublishSpec:
    file_exists: bool
    orig_dir_mode: int
    orig_file_mode: int | None


@dataclass(frozen=True, slots=True)
class DirfdWriteOutcome:
    """Outcome of a dirfd-hardened atomic settings write."""

    new_etag: str
    durability_warning: str | None = None
    protection_restore_error: ProtectionRestoreErrorDTO | None = None


def atomic_write_user_settings(
    target_path: Path,
    *,
    expected_etag: str | None,
    prepare_candidate: CandidatePreparer,
) -> DirfdWriteOutcome:
    """Validate and atomically publish user settings under a pinned owner-verified ``dirfd``.

    Callers MUST hold the external settings write lock and have verified live host reachability
    before calling this function.
    """
    folder = target_path.parent
    try:
        os.lstat(folder)
        folder_exists = True
    except FileNotFoundError:
        folder_exists = False
    except OSError as error:
        raise SettingsServiceError(
            403, "settings-not-accessible", f"cannot inspect {folder}: {error}"
        ) from error

    if not folder_exists:
        return _write_into_absent_folder(
            target_path, expected_etag=expected_etag, prepare_candidate=prepare_candidate
        )
    return _write_into_existing_folder(
        target_path, expected_etag=expected_etag, prepare_candidate=prepare_candidate
    )


def _write_into_absent_folder(
    target_path: Path,
    *,
    expected_etag: str | None,
    prepare_candidate: CandidatePreparer,
) -> DirfdWriteOutcome:
    folder = target_path.parent
    _verify_writable_owned_ancestor(folder)
    if expected_etag is not None:
        raise SettingsServiceError(
            409,
            "settings-modified-externally",
            "expected an existing settings file, but the file does not exist",
        )
    new_bytes = prepare_candidate({}, False, None)
    try:
        folder.mkdir(parents=True, mode=0o700, exist_ok=False)
    except FileExistsError:
        return _write_into_existing_folder(
            target_path, expected_etag=expected_etag, prepare_candidate=prepare_candidate
        )
    except OSError as error:
        raise SettingsServiceError(
            403,
            "settings-parent-not-writable",
            f"cannot create settings directory {folder}: {error}",
        ) from error
    dirfd = _open_verified_owner_dirfd(folder)
    try:
        os.fchmod(dirfd, 0o700)
        return _publish_in_dirfd(
            dirfd,
            target_path.name,
            new_bytes=new_bytes,
            spec=_PublishSpec(file_exists=False, orig_dir_mode=0o700, orig_file_mode=None),
        )
    finally:
        os.close(dirfd)


def _write_into_existing_folder(
    target_path: Path,
    *,
    expected_etag: str | None,
    prepare_candidate: CandidatePreparer,
) -> DirfdWriteOutcome:
    folder = target_path.parent
    name = target_path.name
    dirfd = _open_verified_owner_dirfd(folder)
    try:
        orig_dir_mode = stat.S_IMODE(os.fstat(dirfd).st_mode)
        file_exists, orig_file_mode, current_etag, base_doc = _inspect_target_in_dirfd(
            dirfd, target_path, name
        )
        if expected_etag != current_etag:
            raise SettingsServiceError(
                409,
                "settings-modified-externally",
                "settings file changed on disk since it was last read; reload and retry",
                payload={"currentEtag": current_etag},
            )
        new_bytes = prepare_candidate(base_doc, file_exists, current_etag)
        return _publish_in_dirfd(
            dirfd,
            name,
            new_bytes=new_bytes,
            spec=_PublishSpec(
                file_exists=file_exists,
                orig_dir_mode=orig_dir_mode,
                orig_file_mode=orig_file_mode,
            ),
        )
    finally:
        os.close(dirfd)


def _verify_writable_owned_ancestor(folder: Path) -> None:
    """Confirm nearest existing ancestor is an owned writable directory without ``chmod``."""
    cursor = folder.parent
    while True:
        try:
            st = os.lstat(cursor)
            break
        except FileNotFoundError:
            parent = cursor.parent
            if parent == cursor:
                raise SettingsServiceError(
                    403,
                    "settings-parent-not-writable",
                    f"no existing ancestor directory found for {folder}",
                ) from None
            cursor = parent
        except OSError as error:
            raise SettingsServiceError(
                403,
                "settings-parent-not-writable",
                f"cannot inspect ancestor directory {cursor}: {error}",
            ) from error
    if stat.S_ISLNK(st.st_mode):
        raise SettingsServiceError(
            403,
            "settings-symlink-refused",
            f"ancestor {cursor} is a symlink; refusing to create settings directory",
        )
    if not stat.S_ISDIR(st.st_mode):
        raise SettingsServiceError(
            403,
            "settings-not-directory",
            f"ancestor {cursor} is not a directory",
        )
    if st.st_uid != os.geteuid():
        raise SettingsServiceError(
            403,
            "settings-not-owned",
            f"ancestor directory {cursor} is not owned by the current user",
        )
    if not (stat.S_IMODE(st.st_mode) & 0o200):
        raise SettingsServiceError(
            403,
            "settings-parent-not-writable",
            f"ancestor directory {cursor} is not writable; refusing to chmod ancestors",
        )


def _open_verified_owner_dirfd(folder: Path) -> int:
    try:
        dirfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as error:
        if error.errno == errno.ELOOP or _is_symlink_path(folder):
            raise SettingsServiceError(
                403,
                "settings-symlink-refused",
                f"{folder} is a symlink; symlinks are refused for user settings",
            ) from error
        if error.errno == errno.ENOTDIR:
            raise SettingsServiceError(
                403,
                "settings-not-directory",
                f"{folder} is not a directory",
            ) from error
        raise SettingsServiceError(
            403,
            "settings-not-accessible",
            f"cannot open settings directory {folder}: {error}",
        ) from error
    try:
        st = os.fstat(dirfd)
        if not stat.S_ISDIR(st.st_mode):
            raise SettingsServiceError(
                403, "settings-not-directory", f"{folder} is not a directory"
            )
        if st.st_uid != os.geteuid():
            raise SettingsServiceError(
                403,
                "settings-not-owned",
                f"settings directory {folder} is not owned by the current user",
            )
    except BaseException:
        os.close(dirfd)
        raise
    return dirfd


def _is_symlink_path(path: Path) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except OSError:
        return False


def _inspect_target_in_dirfd(
    dirfd: int, target_path: Path, name: str
) -> tuple[bool, int | None, str | None, dict[str, Any]]:
    try:
        st = os.lstat(name, dir_fd=dirfd)
    except FileNotFoundError:
        return False, None, None, {}
    except OSError as error:
        raise SettingsServiceError(
            403, "settings-not-accessible", f"cannot inspect {target_path}: {error}"
        ) from error
    if stat.S_ISLNK(st.st_mode):
        raise SettingsServiceError(
            403,
            "settings-symlink-refused",
            f"{target_path} is a symlink; symlinks are refused for user settings",
        )
    if not stat.S_ISREG(st.st_mode):
        raise SettingsServiceError(
            403,
            "settings-not-regular-file",
            f"{target_path} is not a regular file",
        )
    if st.st_uid != os.geteuid():
        raise SettingsServiceError(
            403,
            "settings-not-owned",
            f"{target_path} is not owned by the current user",
        )
    orig_file_mode = stat.S_IMODE(st.st_mode)
    raw_bytes = read_regular_bytes_in_dirfd(dirfd, name, require_owner=True)
    etag = hashlib.sha256(raw_bytes).hexdigest()
    doc, parse_error = parse_settings_json_object(raw_bytes, target_path)
    if parse_error is not None:
        raise SettingsServiceError(
            409,
            "settings-corrupt",
            f"existing settings file is corrupt and will not be overwritten: {parse_error}",
        )
    return True, orig_file_mode, etag, doc


def _publish_in_dirfd(
    dirfd: int,
    name: str,
    *,
    new_bytes: bytes,
    spec: _PublishSpec,
) -> DirfdWriteOutcome:
    dir_was_closed = not bool(spec.orig_dir_mode & 0o200)
    target_file_mode = (
        spec.orig_file_mode
        if spec.file_exists and spec.orig_file_mode is not None
        else (0o444 if dir_was_closed else 0o600)
    )
    if dir_was_closed:
        os.fchmod(dirfd, spec.orig_dir_mode | 0o200)

    tmp_name: str | None = None
    published = False
    durability_warning: str | None = None
    restore_error: ProtectionRestoreErrorDTO | None = None
    try:
        tmp_name = _stage_temp_file_in_dirfd(dirfd, new_bytes, target_file_mode)
        if spec.file_exists:
            os.replace(tmp_name, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
            published = True
            tmp_name = None
        else:
            try:
                os.link(tmp_name, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
            except FileExistsError as error:
                raise SettingsServiceError(
                    409,
                    "settings-modified-externally",
                    "settings file appeared concurrently during creation; reload and retry",
                ) from error
            published = True
            os.unlink(tmp_name, dir_fd=dirfd)
            tmp_name = None
        try:
            os.fsync(dirfd)
        except OSError as error:
            durability_warning = f"Settings were saved, but directory fsync failed: {error}"
    finally:
        # Unlink any leftover staged temp file BEFORE re-locking the directory.
        if tmp_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dirfd)
        if dir_was_closed:
            restore_error = _restore_dir_mode(dirfd, spec.orig_dir_mode, published=published)

    return DirfdWriteOutcome(
        new_etag=hashlib.sha256(new_bytes).hexdigest(),
        durability_warning=durability_warning,
        protection_restore_error=restore_error,
    )


def _stage_temp_file_in_dirfd(dirfd: int, data: bytes, target_mode: int) -> str:
    tmp_name = f".settings.json.tmp.{os.getpid()}.{secrets.token_hex(8)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    tmpfd = os.open(tmp_name, flags, 0o600, dir_fd=dirfd)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            count = os.write(tmpfd, view[written:])
            if count <= 0:
                raise OSError("short write while staging settings file")
            written += count
        os.fsync(tmpfd)
        os.fchmod(tmpfd, target_mode)
    except BaseException:
        os.close(tmpfd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_name, dir_fd=dirfd)
        raise
    os.close(tmpfd)
    return tmp_name


def _restore_dir_mode(
    dirfd: int, orig_dir_mode: int, *, published: bool
) -> ProtectionRestoreErrorDTO | None:
    try:
        os.fchmod(dirfd, orig_dir_mode)
        return None
    except OSError as error:
        if not published:
            raise
        return ProtectionRestoreErrorDTO(
            message=f"Settings were saved, but restoring directory permissions failed: {error}",
            currentMode=_current_mode_octal(dirfd),
            expectedMode=f"{orig_dir_mode:04o}",
            closeCommand=_safe_close_command(),
        )


def _current_mode_octal(dirfd: int) -> str:
    try:
        return f"{stat.S_IMODE(os.fstat(dirfd).st_mode):04o}"
    except OSError:
        return "unknown"


def _safe_close_command() -> str:
    try:
        return str(user_settings_protection_report()["closeCommand"])
    except (OSError, ValueError):
        return (
            'chmod 444 "$HOME/.config/agents-remember/settings.json" && '
            'chmod 555 "$HOME/.config/agents-remember"'
        )
