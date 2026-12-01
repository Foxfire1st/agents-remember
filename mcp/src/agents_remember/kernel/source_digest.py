"""The build's identity: the content address of the importable Python source.

The rule exists once, here. The serving build stamp (``serving/build_info.py``) and the seat
forwarder both use this function, so a forwarder and a server that read the same package name
the same build. Standard library only: the forwarder loads this file by its path.

The walk uses ``os`` alone and no path objects. Every thread of every seat runs a forwarder that
computes the identity at its start, and a process keeps the memory such a walk has taken: with
path objects for some 1,400 files that was 6 MiB per forwarder.
"""

import os
import time

try:  # the interpreter's built-in SHA-2; ``hashlib`` would load OpenSSL into every forwarder
    from _sha2 import sha256  # pyright: ignore[reportMissingImports]
except ImportError:  # pragma: no cover - an interpreter without the built-in module
    from hashlib import sha256

_DOMAIN = b"agents-remember-python-source-v1\0"
_CACHE_FOLDER = "__pycache__"


class TimeOver(Exception):
    """The caller's deadline passed before every file was read."""


def _is_file(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_file()
    except OSError:
        return False


def _python_files(root: str, folder: tuple[str, ...], found: list[tuple[str, ...]]) -> None:
    """Add the Python files under ``folder`` to ``found``, each as the parts of its relative path.

    A link to a folder is not followed, and a folder that cannot be listed is left out.
    """

    try:
        entries = os.scandir(os.path.join(root, *folder))
    except OSError:
        return
    with entries:
        for entry in entries:
            parts = (*folder, entry.name)
            if entry.is_dir(follow_symlinks=False):
                _python_files(root, parts, found)
            elif entry.name.endswith(".py") and _is_file(entry):
                found.append(parts)


def _in_time(deadline: float | None) -> None:
    """``TimeOver`` once ``deadline``, on the clock of ``time.monotonic``, has passed."""

    if deadline is not None and time.monotonic() >= deadline:
        raise TimeOver


def runtime_source_digest(
    package_root: str | os.PathLike[str], deadline: float | None = None
) -> str | None:
    """Content-address the importable Python source without cache or path noise.

    The package version and checkout commit are insufficient for equal-version wheels and
    dirty source candidates. Hashing sorted relative paths plus file bytes makes those
    artifacts distinguishable while remaining stable when the same package moves.

    ``deadline``, on the clock of ``time.monotonic``, is looked at before each file is read and
    once more after the last: once it has passed, ``TimeOver`` is raised and no identity is given,
    so a read that ends after the deadline counts for nothing.
    """
    root = os.fspath(package_root)
    found: list[tuple[str, ...]] = []
    try:
        if _CACHE_FOLDER not in root.split(os.sep):
            _python_files(root, (), found)
        # Sorted part by part, as path objects sort: a file's place does not depend on how a
        # separator compares with the other characters of a name.
        sources = sorted(parts for parts in found if _CACHE_FOLDER not in parts)
        if not sources:
            return None
        digest = sha256(_DOMAIN)
        for parts in sources:
            _in_time(deadline)
            with open(os.path.join(root, *parts), "rb", buffering=0) as stream:
                body = stream.read()
            digest.update("/".join(parts).encode("utf-8"))
            digest.update(b"\0")
            digest.update(str(len(body)).encode("ascii"))
            digest.update(b"\0")
            digest.update(body)
    except OSError:
        return None
    _in_time(deadline)
    return f"sha256:{digest.hexdigest()}"
