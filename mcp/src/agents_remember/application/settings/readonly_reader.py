"""Write-free, chmod-free dirfd reader for user settings files."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.application.settings.errors import SettingsServiceError


@dataclass(frozen=True, slots=True)
class ReadonlySettingsSnapshot:
    """Write-free, chmod-free observation of the user settings file."""

    exists: bool
    etag: str | None
    document: dict[str, Any]
    load_error: str | None = None


def read_user_settings_readonly(target_path: Path) -> ReadonlySettingsSnapshot:
    """Read ``target_path`` strictly read-only without mutating bytes or permissions."""
    folder = target_path.parent
    name = target_path.name
    try:
        dirfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return ReadonlySettingsSnapshot(exists=False, etag=None, document={})
    except OSError as error:
        return ReadonlySettingsSnapshot(
            exists=False,
            etag=None,
            document={},
            load_error=f"cannot open settings directory {folder}: {error}",
        )
    try:
        return _read_inside_dirfd_readonly(dirfd, target_path, name)
    finally:
        os.close(dirfd)


def read_regular_bytes_in_dirfd(dirfd: int, name: str, *, require_owner: bool) -> bytes:
    """Read all bytes of regular file ``name`` inside ``dirfd`` with ``O_NOFOLLOW``."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dirfd)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise SettingsServiceError(
                403,
                "settings-symlink-refused",
                f"{name} is a symlink; symlinks are refused",
            ) from error
        raise SettingsServiceError(
            403, "settings-not-readable", f"cannot read {name}: {error}"
        ) from error
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SettingsServiceError(
                403, "settings-not-regular-file", f"{name} is not a regular file"
            )
        if require_owner and st.st_uid != os.geteuid():
            raise SettingsServiceError(
                403, "settings-not-owned", f"{name} is not owned by the current user"
            )
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def parse_settings_json_object(raw_bytes: bytes, path: Path) -> tuple[dict[str, Any], str | None]:
    """Decode UTF-8 JSON object or return an explicit parse error."""
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as error:
        return {}, f"{path} is not valid UTF-8: {error}"
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as error:
        return {}, f"{path} is not valid JSON: {error}"
    if not isinstance(parsed, dict):
        return {}, f"{path} must hold a JSON object"
    return parsed, None


def _read_inside_dirfd_readonly(
    dirfd: int, target_path: Path, name: str
) -> ReadonlySettingsSnapshot:
    try:
        st = os.lstat(name, dir_fd=dirfd)
    except FileNotFoundError:
        return ReadonlySettingsSnapshot(exists=False, etag=None, document={})
    except OSError as error:
        return ReadonlySettingsSnapshot(
            exists=False,
            etag=None,
            document={},
            load_error=f"cannot inspect {target_path}: {error}",
        )
    if stat.S_ISLNK(st.st_mode):
        return ReadonlySettingsSnapshot(
            exists=True,
            etag=None,
            document={},
            load_error=f"{target_path} is a symlink; symlinks are refused for user settings",
        )
    if not stat.S_ISREG(st.st_mode):
        return ReadonlySettingsSnapshot(
            exists=True,
            etag=None,
            document={},
            load_error=f"{target_path} is not a regular file",
        )
    try:
        raw_bytes = read_regular_bytes_in_dirfd(dirfd, name, require_owner=False)
    except (OSError, SettingsServiceError) as error:
        return ReadonlySettingsSnapshot(
            exists=True,
            etag=None,
            document={},
            load_error=f"cannot read {target_path}: {error}",
        )
    etag = hashlib.sha256(raw_bytes).hexdigest()
    doc, parse_error = parse_settings_json_object(raw_bytes, target_path)
    return ReadonlySettingsSnapshot(exists=True, etag=etag, document=doc, load_error=parse_error)
