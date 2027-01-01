"""Low-level atomic CAS filesystem primitives for curation-pipeline publication (0 regexes)."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import os
import secrets
import stat
import subprocess
import tempfile
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from agents_remember.kernel.git_command import run_git

from .config import HarnessAbort, StopReason
from .lease import shield_sigterm

_GIT_CAT_TIMEOUT_SECONDS = 30.0
AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_RENAME_EXCHANGE = 2


@dataclass(frozen=True, slots=True)
class _TreeEntry:
    """Mode and Git blob SHA for one path in a Git tree (zero file bytes held in RAM)."""

    mode: int
    blob_sha: str
    raw_mode: str = "100644"

    @property
    def is_regular(self) -> bool:
        return self.raw_mode in ("100644", "100755")


@dataclass(frozen=True, slots=True)
class _ActivePreCheck:
    dst: Path
    rel: str
    pre_entry: _TreeEntry | None
    on_commit: Callable[[_TreeEntry], None] | None = None


_ACTIVE_PRE_CHECK: ContextVar[_ActivePreCheck | None] = ContextVar(
    "_ar_active_pre_check", default=None
)


def _git_blob_sha(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()


def _read_tree_manifest(repo: Path, tree_sha: str) -> dict[str, _TreeEntry]:
    proc = run_git(repo, ["ls-tree", "-r", "-z", tree_sha])
    if proc.returncode != 0:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"git ls-tree failed: {proc.stderr.strip()}"
        )
    entries: dict[str, _TreeEntry] = {}
    for record in proc.stdout.split("\0"):
        if "\t" in record:
            meta, rel = record.split("\t", 1)
            parts = meta.split(" ")
            if len(parts) == 3 and parts[1] == "blob":
                raw_mode = parts[0]
                entries[rel] = _TreeEntry(
                    0o755 if raw_mode == "100755" else 0o644, parts[2], raw_mode
                )
    return entries


def _read_git_blob(repo: Path, blob_sha: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "blob", blob_sha],
        capture_output=True,
        check=False,
        timeout=_GIT_CAT_TIMEOUT_SECONDS,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace")
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"git cat-file failed ({blob_sha}): {err}"
        )
    return proc.stdout


def _renameat2(src: Path, dst: Path, flags: int) -> None:
    """Invoke Linux ``renameat2(2)`` atomically; raise ``OSError(ENOSYS)`` if unavailable."""
    libc = ctypes.CDLL(None, use_errno=True)
    fn = getattr(libc, "renameat2", None)
    if fn is None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS), str(src), None, str(dst))
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    ctypes.set_errno(0)
    rc = fn(AT_FDCWD, os.fsencode(src), AT_FDCWD, os.fsencode(dst), flags)
    if rc != 0:
        err = ctypes.get_errno() or errno.EIO
        raise OSError(err, os.strerror(err), str(src), None, str(dst))


_NON_REGULAR_ERRNOS = frozenset({errno.ENOENT, errno.ELOOP, errno.EISDIR, errno.ENOTDIR})


def _read_regular_file_bytes(
    path: Path, *, raise_io_error: bool = False
) -> tuple[bytes, int] | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError as err:
        if raise_io_error and err.errno not in _NON_REGULAR_ERRNOS:
            raise
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        handle = os.fdopen(fd, "rb")
        fd = -1
        with handle:
            data = handle.read()
        return data, (0o755 if (st.st_mode & 0o100) else 0o644)
    except OSError:
        if raise_io_error:
            raise
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def _matches_tree_entry(path: Path, entry: _TreeEntry, *, raise_io_error: bool = False) -> bool:
    if not entry.is_regular:
        return False
    loaded = _read_regular_file_bytes(path, raise_io_error=raise_io_error)
    if loaded is None:
        return False
    data, mode = loaded
    return _git_blob_sha(data) == entry.blob_sha and (
        bool(mode & 0o100) == bool(entry.mode & 0o100)
    )


def _entry_for_file(path: Path, *, raise_io_error: bool = False) -> _TreeEntry | None:
    loaded = _read_regular_file_bytes(path, raise_io_error=raise_io_error)
    if loaded is None:
        return None
    data, mode = loaded
    return _TreeEntry(mode, _git_blob_sha(data))


def _verify_live_matches_pre(dst: Path, rel: str, pre_entry: _TreeEntry | None) -> None:
    if pre_entry is None:
        try:
            os.lstat(dst)
        except FileNotFoundError:
            return
        except OSError as err:
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"unreadable live target {rel!r}: {err}"
            ) from err
        raise HarnessAbort(StopReason.CHECKPOINT_DRIFT, f"concurrent external creation on {rel!r}")
    try:
        matched = _matches_tree_entry(dst, pre_entry, raise_io_error=True)
    except OSError as err:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"unreadable live target {rel!r}: {err}"
        ) from err
    if not matched:
        raise HarnessAbort(StopReason.CHECKPOINT_DRIFT, f"concurrent external edit on {rel!r}")


def _prune_empty_parents(start: Path, root: Path) -> None:
    parent = start
    while parent != root and parent.is_dir():
        try:
            parent.rmdir()
        except OSError:
            return
        parent = parent.parent


def _install_new_checked(
    tmp: Path,
    dst: Path,
    rel: str,
    *,
    on_commit: Callable[[], None] | None = None,
) -> None:
    _verify_live_matches_pre(dst, rel, None)
    with shield_sigterm():
        linked = False
        try:
            os.link(tmp, dst)
            linked = True
        except FileExistsError as err:
            raise HarnessAbort(
                StopReason.CHECKPOINT_DRIFT, f"concurrent external creation on {rel!r}"
            ) from err
        except OSError:
            try:
                _renameat2(tmp, dst, _RENAME_NOREPLACE)
            except FileExistsError as err:
                raise HarnessAbort(
                    StopReason.CHECKPOINT_DRIFT, f"concurrent external creation on {rel!r}"
                ) from err
            except OSError as err:
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"atomic renameat2(RENAME_NOREPLACE) unsupported for {rel!r}: {err}",
                ) from err
        if on_commit is not None:
            on_commit()
        if linked:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)


def _reverse_displaced_exchange(
    tmp: Path, dst: Path, rel: str, written_entry: _TreeEntry | None
) -> None:
    """Restore displaced bytes to ``dst`` only while ``dst`` still holds our candidate write."""
    try:
        still_ours = written_entry is None or _matches_tree_entry(
            dst, written_entry, raise_io_error=True
        )
        displaced_entry = _entry_for_file(tmp, raise_io_error=True) if still_ours else None
    except OSError as err:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"unreadable exchange reversal on {rel!r}; preserved displaced bytes at {tmp.name!r}: {err}",
        ) from err
    if not still_ours:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            f"concurrent multi-writer conflict on {rel!r}; preserved displaced bytes at {tmp.name!r}",
        )
    try:
        _renameat2(tmp, dst, _RENAME_EXCHANGE)
    except FileNotFoundError:
        try:
            _renameat2(tmp, dst, _RENAME_NOREPLACE)
        except OSError as err:
            raise HarnessAbort(
                StopReason.CHECKPOINT_DRIFT,
                f"concurrent edit conflict on {rel!r}; preserved displaced bytes at {tmp.name!r}: {err}",
            ) from err
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT, f"concurrent external edit on {rel!r}"
        ) from None
    except OSError as err:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            f"exchange reversal failed on {rel!r}; preserved displaced bytes at {tmp.name!r}: {err}",
        ) from err
    try:
        restored_ours = written_entry is None or _matches_tree_entry(
            tmp, written_entry, raise_io_error=True
        )
    except OSError as err:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"unreadable post-reversal verification on {rel!r}; preserved bytes at {tmp.name!r}: {err}",
        ) from err
    if restored_ours:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise HarnessAbort(StopReason.CHECKPOINT_DRIFT, f"concurrent external edit on {rel!r}")
    if displaced_entry is not None:
        with contextlib.suppress(OSError):
            if _matches_tree_entry(dst, displaced_entry, raise_io_error=True):
                _renameat2(tmp, dst, _RENAME_EXCHANGE)
    raise HarnessAbort(
        StopReason.CHECKPOINT_DRIFT,
        f"concurrent multi-writer conflict on {rel!r}; preserved displaced bytes at {tmp.name!r}",
    )


@dataclass(frozen=True, slots=True)
class _ExchangeHooks:
    written_entry: _TreeEntry | None = None
    on_commit: Callable[[], None] | None = None
    on_displaced: Callable[[], None] | None = None


def _exchange_existing_checked(
    tmp: Path,
    dst: Path,
    rel: str,
    pre_entry: _TreeEntry,
    *,
    hooks: _ExchangeHooks | None = None,
) -> None:
    eff = hooks or _ExchangeHooks()
    _verify_live_matches_pre(dst, rel, pre_entry)
    with shield_sigterm():
        try:
            _renameat2(tmp, dst, _RENAME_EXCHANGE)
        except FileNotFoundError as err:
            raise HarnessAbort(
                StopReason.CHECKPOINT_DRIFT, f"concurrent external deletion on {rel!r}"
            ) from err
        except OSError as err:
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"atomic renameat2(RENAME_EXCHANGE) unsupported for {rel!r}: {err}",
            ) from err
        if eff.on_displaced is not None:
            eff.on_displaced()
        try:
            matched_pre = _matches_tree_entry(tmp, pre_entry, raise_io_error=True)
        except OSError as err:
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"unreadable displaced temp verification on {rel!r}; preserved displaced bytes at {tmp.name!r}: {err}",
            ) from err
        if matched_pre:
            if eff.on_commit is not None:
                eff.on_commit()
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            return
        _reverse_displaced_exchange(tmp, dst, rel, eff.written_entry)


def _move_to_unique_delete_temp(dst: Path, rel: str) -> Path:
    for _ in range(8):
        tmp_del = dst.with_name(f".{dst.name}.{os.getpid()}.{secrets.token_hex(8)}.tx-del")
        try:
            _renameat2(dst, tmp_del, _RENAME_NOREPLACE)
        except FileExistsError:
            continue
        except FileNotFoundError as err:
            raise HarnessAbort(
                StopReason.CHECKPOINT_DRIFT, f"concurrent external deletion on {rel!r}"
            ) from err
        except OSError as err:
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"atomic renameat2(RENAME_NOREPLACE) unsupported for delete {rel!r}: {err}",
            ) from err
        return tmp_del
    raise HarnessAbort(
        StopReason.SCHEMA_OR_REGISTRY_DRIFT,
        f"could not allocate unique delete temp path for {rel!r}",
    )


def _delete_existing_checked(
    dst: Path,
    rel: str,
    pre_entry: _TreeEntry | None,
    *,
    on_commit: Callable[[], None] | None = None,
) -> None:
    if pre_entry is None:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"missing pre_tree entry for {rel!r}"
        )
    _verify_live_matches_pre(dst, rel, pre_entry)
    with shield_sigterm():
        tmp_del = _move_to_unique_delete_temp(dst, rel)
        try:
            matched_del = _matches_tree_entry(tmp_del, pre_entry, raise_io_error=True)
        except OSError as err:
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"unreadable delete verification on {rel!r}; preserved displaced bytes at {tmp_del.name!r}: {err}",
            ) from err
        if matched_del:
            if on_commit is not None:
                on_commit()
            with contextlib.suppress(OSError):
                tmp_del.unlink(missing_ok=True)
            return
        try:
            _renameat2(tmp_del, dst, _RENAME_NOREPLACE)
        except FileExistsError:
            raise HarnessAbort(
                StopReason.CHECKPOINT_DRIFT,
                f"concurrent external creation on {rel!r}; preserved displaced bytes at {tmp_del.name!r}",
            ) from None
        except OSError as err:
            raise HarnessAbort(
                StopReason.CHECKPOINT_DRIFT,
                f"delete reversal failed on {rel!r}; preserved displaced bytes at {tmp_del.name!r}: {err}",
            ) from err
        raise HarnessAbort(StopReason.CHECKPOINT_DRIFT, f"concurrent external edit on {rel!r}")


def _write_unique_temp(dst: Path, data: bytes, mode: int) -> Path:
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tx-tmp", dir=dst.parent)
    tmp = Path(raw_tmp)
    try:
        handle = os.fdopen(fd, "wb")
        fd = -1
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    return tmp


def write_atomic_bytes(dst: Path, data: bytes, mode: int = 0o644) -> None:
    """Atomically write ``data`` to ``dst`` via unique temp, fsync, and guarded create/exchange."""
    norm_mode = 0o755 if (mode & 0o100) else 0o644
    written_entry = _TreeEntry(norm_mode, _git_blob_sha(data))
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = _write_unique_temp(dst, data, mode)
    tmp_holds_displaced = False

    def _mark_displaced() -> None:
        nonlocal tmp_holds_displaced
        tmp_holds_displaced = True

    try:
        active = _ACTIVE_PRE_CHECK.get()
        if active is not None and active.dst == dst:
            cb = None if active.on_commit is None else lambda: active.on_commit(written_entry)
            if active.pre_entry is None:
                _install_new_checked(tmp, dst, active.rel, on_commit=cb)
            else:
                _exchange_existing_checked(
                    tmp,
                    dst,
                    active.rel,
                    active.pre_entry,
                    hooks=_ExchangeHooks(written_entry, cb, _mark_displaced),
                )
            return
        os.replace(tmp, dst)
    except BaseException:
        if not tmp_holds_displaced:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
        raise


def _restore_bytes_checked(
    dst: Path, rel: str, expected: _TreeEntry | None, data: bytes, mode: int
) -> None:
    token = _ACTIVE_PRE_CHECK.set(_ActivePreCheck(dst, rel, expected))
    try:
        write_atomic_bytes(dst, data, mode)
    except HarnessAbort as err:
        if err.stop_reason is not StopReason.CHECKPOINT_DRIFT:
            raise
    finally:
        _ACTIVE_PRE_CHECK.reset(token)


__all__ = [
    "AT_FDCWD",
    "_ACTIVE_PRE_CHECK",
    "_RENAME_EXCHANGE",
    "_RENAME_NOREPLACE",
    "_ActivePreCheck",
    "_TreeEntry",
    "_delete_existing_checked",
    "_exchange_existing_checked",
    "_git_blob_sha",
    "_install_new_checked",
    "_matches_tree_entry",
    "_prune_empty_parents",
    "_read_git_blob",
    "_read_regular_file_bytes",
    "_read_tree_manifest",
    "_renameat2",
    "_restore_bytes_checked",
    "_verify_live_matches_pre",
    "write_atomic_bytes",
]
