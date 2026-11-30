"""A persistent store of parsed memory documents, keyed by blob, path and model version (LRL-R06).

A document's model is a function of its exact bytes and of the parser's own model, so a build that
reads the same document again need not parse it again. This store keeps each successfully parsed
document, keyed by the Git blob id it was read from, the path it lives at, and
:data:`RECORD_MODEL_REVISION` -- the constant that moves exactly when the parsed record model
changes. It is its own file inside the derived-index cache directory and survives processes, so the
build after a one-document tree diff parses the one document that changed and loads the rest.

**Never trusted.** An entry is used only after its keys, the digest of the source bytes and the set
of fields its document supplied all match the file being read, and after the payload restores one
of the knowledge-file model classes. Unpickling runs under an unpickler that admits only those
classes, so a corrupt or foreign entry cannot run anything: it fails a check and the document is
parsed again. A failure of the store itself -- unreadable, unwritable, locked -- is a miss, never an
error: the build then parses everything, which is slower and no less correct.

**Bounded by construction (D2/D3).** The store holds at most ``max_bytes`` of retained documents.
Every flush that grows it evicts the least recently used entries down to that bound, so the build
that wrote them is also their reclamation owner; nothing else has to run for the store to stay
bounded. Writes and eviction take the same per-store lock the index cache takes per destination,
with the same capability and timeout fallbacks.
"""

from __future__ import annotations

import contextlib
import io
import logging
import pickle
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any, Final

import apsw

from agents_remember.errors import LockCapabilityError
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.memory.knowledge_index.schema import RECORD_MODEL_REVISION
from agents_remember.models.knowledge_files.documents import SCHEMA_MODELS
from agents_remember.models.knowledge_files.shapes import FileModel

logger = logging.getLogger(__name__)

PARSE_CACHE_FORMAT: Final = "ar-parse-cache/v1"
#: The retained documents one store may hold. A converted memory tree's parsed documents are tens
#: of megabytes, so this keeps the recent trees of a normal working set without growing unbounded.
DEFAULT_MAX_BYTES: Final = 1024 * 1024 * 1024
#: The store is one file *inside* the index cache directory, under a name the cache's own
#: enumeration does not take for an index (it counts ``*.sqlite``), so one directory holds both and
#: neither store's budget counts the other. It is never a directory, because every reader of the
#: cache directory may walk its files and read them.
STORE_NAME: Final = "parses.store"
_WRITE_LOCK_WAIT_SECONDS: Final = 60


# The columns one store file must have; a file of another shape is dropped and rebuilt.
_COLUMNS: Final = (
    "blob",
    "path",
    "schema",
    "bytes",
    "fields",
    "document",
    "size",
    "written",
    "used",
)

_DDL: Final[tuple[str, ...]] = (
    """
CREATE TABLE IF NOT EXISTS pc_meta (
  name TEXT PRIMARY KEY NOT NULL,
  value TEXT NOT NULL
) STRICT
""",
    """
CREATE TABLE IF NOT EXISTS pc_document (
  blob TEXT NOT NULL,
  path TEXT NOT NULL,
  schema TEXT NOT NULL,
  bytes TEXT NOT NULL,
  fields TEXT NOT NULL,
  document BLOB NOT NULL,
  size INTEGER NOT NULL,
  written REAL NOT NULL,
  used REAL NOT NULL,
  PRIMARY KEY (blob, path)
) STRICT
""",
    "CREATE INDEX IF NOT EXISTS pc_document_used ON pc_document (used)",
)

_INSERT: Final = (
    "INSERT INTO pc_document (blob, path, schema, bytes, fields, document, size, written, used) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(blob, path) DO UPDATE SET schema=excluded.schema, bytes=excluded.bytes, "
    "fields=excluded.fields, document=excluded.document, size=excluded.size, "
    "written=excluded.written, used=excluded.used"
)

# The schema name each parsed model is written as; a model this store cannot name is not kept.
_SCHEMAS_BY_MODEL: Final[dict[type[FileModel], str]] = {
    model: name for name, model in SCHEMA_MODELS.items()
}
# Only classes this package defines may be rebuilt from a stored payload: an entry is untrusted
# input, and no other import or callable has any business inside one.
_ALLOWED_MODULE_PREFIX: Final = "agents_remember.models."
# Pickle's own plumbing for ordinary objects, plus the scalar types the models hold.
_ALLOWED_PICKLE_NAMES: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("builtins", "object"),
        ("builtins", "set"),
        ("builtins", "frozenset"),
        ("builtins", "bytearray"),
        ("copyreg", "_reconstructor"),
        ("copyreg", "__newobj__"),
        ("copyreg", "__newobj_ex__"),
        ("collections", "OrderedDict"),
        ("datetime", "date"),
        ("datetime", "datetime"),
        ("datetime", "time"),
        ("datetime", "timedelta"),
        ("datetime", "timezone"),
        ("decimal", "Decimal"),
        ("uuid", "UUID"),
    }
)


class _DocumentUnpickler(pickle.Unpickler):
    """A payload raises unless every class it names is a knowledge-file model or an allowed scalar."""

    def find_class(self, module: str, name: str) -> Any:
        resolved = _RESOLVED_CLASSES.get((module, name))
        if resolved is not None:
            return resolved
        if module.startswith(_ALLOWED_MODULE_PREFIX) or (module, name) in _ALLOWED_PICKLE_NAMES:
            found = super().find_class(module, name)
            _RESOLVED_CLASSES[(module, name)] = found
            return found
        raise pickle.UnpicklingError(f"{module}.{name} is not a knowledge-file model")


# One payload names the same nested classes thousands of times; each admissible name resolves once.
_RESOLVED_CLASSES: dict[tuple[str, str], Any] = {}


class ParseCache:
    """One store beside the index cache. Lookups answer a parsed model or ``None`` and never raise."""

    def __init__(
        self,
        directory: Path,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        version: int = RECORD_MODEL_REVISION,
    ) -> None:
        self.directory = directory
        self.path = directory / STORE_NAME
        self.max_bytes = max_bytes
        self.version = version
        self.hits = 0
        self.misses = 0
        self._connection: apsw.Connection | None = None
        self._pending: dict[tuple[str, str], tuple[str, str, str, bytes, int]] = {}
        self._touched: dict[tuple[str, str], None] = {}
        self._broken = False
        self._open()

    # -- the build's two calls -------------------------------------------------------------------

    def get(self, blob: str, path: str, digest: str) -> FileModel | None:
        """The model this store kept for ``blob`` at ``path``, or ``None`` (one miss, whatever the cause)."""

        document = None if self._broken else self._load(self._row(blob, path), blob, path, digest)
        if document is None:
            self.misses += 1
            return None
        self.hits += 1
        self._touched[(blob, path)] = None
        return document

    def put(self, blob: str, path: str, digest: str, document: FileModel) -> None:
        """Keep one successfully parsed document for the next build; a model it cannot name is skipped.

        The entry records the exact set of fields the document supplied, because the exact-content
        digest is taken over those fields alone: a restore that added or lost one would change a
        record's meaning.
        """

        if self._broken:
            return
        schema = _SCHEMAS_BY_MODEL.get(type(document))
        if schema is None:
            return
        payload = pickle.dumps(document, protocol=pickle.HIGHEST_PROTOCOL)
        fields = ",".join(sorted(document.model_fields_set))
        size = len(payload) + len(schema) + len(blob) + len(path) + len(digest) + len(fields)
        self._pending[(blob, path)] = (schema, digest, fields, payload, size)

    def flush(self) -> None:
        """Write every buffered parse, refresh the recency of every hit, and evict down to the bound."""

        if self._broken:
            return
        try:
            with self._write_guard():
                self._store()
                self._evict()
        except (apsw.Error, OSError) as error:
            self._fail(error)

    def close(self) -> None:
        """Flush what is buffered and release the store; callers own this cache's lifetime."""

        self.flush()
        if self._connection is not None:
            with contextlib.suppress(apsw.Error):
                self._connection.close()
            self._connection = None

    @property
    def retained_bytes(self) -> int:
        """The bytes of retained documents, which is what :attr:`max_bytes` bounds."""

        connection = self._connection
        if connection is None or self._broken:
            return 0
        try:
            row = connection.execute("SELECT COALESCE(SUM(size), 0) FROM pc_document").fetchone()
        except apsw.Error:
            return 0
        return 0 if row is None else int(row[0])

    # -- the store ---------------------------------------------------------------------------------

    def _open(self) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            connection = apsw.Connection(str(self.path))
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("PRAGMA synchronous=OFF")
            # The rollback journal is the fallback when another process holds the file: the store
            # still works, it only makes concurrent readers wait for a write.
            with contextlib.suppress(apsw.Error):
                connection.execute("PRAGMA journal_mode=WAL")
            for statement in _DDL:
                connection.execute(statement)
            self._connection = connection
            # A store reopened under a smaller bound, or left over budget by a killed build, is
            # brought inside it before any caller reads from it; the same lock orders the writes.
            with self._write_guard():
                self._adopt_version(connection)
                self._evict()
        except (apsw.Error, OSError) as error:
            self._fail(error)

    def _adopt_version(self, connection: apsw.Connection) -> None:
        """Drop every entry when the store's shape or the parser's model moved; one bump rebuilds."""

        columns = tuple(row[1] for row in connection.execute("PRAGMA table_info(pc_document)"))
        stored = dict(connection.execute("SELECT name, value FROM pc_meta"))
        current = (PARSE_CACHE_FORMAT, str(self.version))
        if columns == _COLUMNS and (stored.get("format"), stored.get("version")) == current:
            return
        connection.execute("BEGIN IMMEDIATE")
        try:
            if columns != _COLUMNS:
                connection.execute("DROP TABLE IF EXISTS pc_document")
                for statement in _DDL:
                    connection.execute(statement)
            connection.execute("DELETE FROM pc_document")
            connection.executemany(
                "INSERT INTO pc_meta (name, value) VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                [("format", PARSE_CACHE_FORMAT), ("version", str(self.version))],
            )
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise

    def _row(self, blob: str, path: str) -> tuple[str, str, str, bytes] | None:
        """The entry's schema, source digest, supplied fields and payload, when it has one."""

        connection = self._connection
        if connection is None:
            return None
        try:
            row = connection.execute(
                "SELECT schema, bytes, fields, document FROM pc_document WHERE blob=? AND path=?",
                (blob, path),
            ).fetchone()
        except apsw.Error as error:
            self._fail(error)
            return None
        if row is None:
            return None
        return str(row[0]), str(row[1]), str(row[2]), bytes(row[3])

    def _load(
        self, row: tuple[str, str, str, bytes] | None, blob: str, path: str, digest: str
    ) -> FileModel | None:
        """The entry restored as its own model class, never one whose key or supplied fields differ."""

        if row is None:
            return None
        schema, stored_digest, stored_fields, payload = row
        model = SCHEMA_MODELS.get(schema)
        if model is None or stored_digest != digest:
            # A schema this build has no model for, or bytes that are not the ones the key names.
            self._forget(blob, path)
            return None
        document = _restored(payload)
        if (
            not isinstance(document, model)
            or ",".join(sorted(document.model_fields_set)) != stored_fields
        ):
            self._forget(blob, path)
            return None
        return document

    def _forget(self, blob: str, path: str) -> None:
        connection = self._connection
        if connection is None:
            return
        with contextlib.suppress(apsw.Error):
            connection.execute("DELETE FROM pc_document WHERE blob=? AND path=?", (blob, path))

    def _store(self) -> None:
        """One transaction for every buffered parse and every hit's recency."""

        connection = self._connection
        if connection is None or (not self._pending and not self._touched):
            return
        now = time.time()
        written = [
            (blob, path, schema, digest, fields, payload, size, now, now)
            for (blob, path), (schema, digest, fields, payload, size) in self._pending.items()
        ]
        used = [(now, blob, path) for blob, path in self._touched]
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.executemany(_INSERT, written)
            connection.executemany("UPDATE pc_document SET used=? WHERE blob=? AND path=?", used)
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        self._pending.clear()
        self._touched.clear()

    def _evict(self) -> None:
        """Remove the least recently used entries until the retained documents fit the bound."""

        connection = self._connection
        if connection is None:
            return
        total = self.retained_bytes
        if total <= self.max_bytes:
            return
        excess = total - self.max_bytes
        removed: list[tuple[str, str]] = []
        for blob, path, size in connection.execute(
            "SELECT blob, path, size FROM pc_document ORDER BY used ASC"
        ):
            if excess <= 0:
                break
            removed.append((str(blob), str(path)))
            excess -= int(size)
        connection.executemany("DELETE FROM pc_document WHERE blob=? AND path=?", removed)
        logger.info(
            "parse cache eviction",
            extra={"removed": len(removed), "budgetBytes": self.max_bytes},
        )

    @contextlib.contextmanager
    def _write_guard(self) -> Generator[None]:
        """The store's one write lock, with the index cache's capability and timeout fallbacks."""

        with contextlib.ExitStack() as lock:
            with contextlib.suppress(LockCapabilityError):
                lock.enter_context(
                    exclusive_file_lock(
                        self.path,
                        "knowledge parse cache",
                        deadline=time.monotonic() + _WRITE_LOCK_WAIT_SECONDS,
                    )
                )
            yield

    def _fail(self, error: BaseException) -> None:
        """The store is unusable: later lookups miss, later writes are dropped, the build parses."""

        self._broken = True
        self._pending.clear()
        self._touched.clear()
        logger.warning("parse cache unavailable at %s: %s", self.path, error)
        if self._connection is not None:
            with contextlib.suppress(apsw.Error):
                self._connection.close()
            self._connection = None


def _restored(payload: bytes) -> object | None:
    """One stored payload's model, or ``None`` when it is not a knowledge-file model at all.

    Anything loading the payload raises -- an unlisted class, a truncated body, a state this
    pydantic version cannot rebuild -- is the entry being untrusted, so it answers nothing.
    """

    try:
        return _DocumentUnpickler(io.BytesIO(payload)).load()
    except Exception as error:
        logger.debug("parse cache entry unreadable: %s", error)
        return None
