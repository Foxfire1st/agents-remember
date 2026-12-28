"""The index's own tables: every relationship of one memory tree, in both directions (MIK-R23 rule 3).

The index file holds two table sets side by side:

* the ``ix_*`` tables below, which answer the lookups of rule 3 directly -- each relationship the
  files record once, from its owner's side, is one row here, indexed on both ends so the reverse
  direction no file records is one ``SELECT`` too;
* the logical tables of the knowledge store's newest schema generation, filled by
  :mod:`.projection`, so the existing read, view and traversal code runs over the index unchanged
  (rule 6).

Nothing here is authored: every row is a join over recorded fields of one tree's files, and deleting
the file loses nothing (the preservation boundary). ``INDEX_FORMAT`` names this layout; a cached
file of another format is treated as absent and rebuilt. ``RECORD_MODEL_REVISION`` names what the
build writes into that layout: it moves only when the parsed record model changes, never when the
serving code changes.
"""

from __future__ import annotations

from typing import Final

# The parsed record-model revision: bump it when the shape of what a build reads from a record
# document or writes from it into the ix_* tables changes without a change to INDEX_DDL. It is not
# derived from the serving build's source digest: a code change that leaves both constants
# unchanged reuses every index, while a change here creates a new cache namespace and a rebuild.
# v2: indexes live AssumptionRecord proposition, basis, attributions, and assessments in ix_fts
# while strictly excluding retired ASM-* records.
RECORD_MODEL_REVISION: Final = 2

# v8: an ``ix_revision`` row carries what a consolidation pass did with the revision it read.
# v5: ``ix_revision`` holds every revision a file of the tree names, with its writer and whether it
# is reviewed, so the writer table is read without the history files that name earlier revisions.
# v4: a record row carries its derived ``state`` (proposed, reviewed, consolidated; NULL when
# retired) and the role, harness and model of its current revision's writer; ``status`` holds only
# a lifecycle word (``retired``, a decision's status), never an old stored state word.
# v3 (MIK-R74): history rows are keyed by (path, id), so two files may hold one row ID.
# v2 (MIK-R25): projected revision rows carry the store's own payload seal, so an index built by v1
# (whose seals the store's revision readers refuse) is rebuilt rather than reused.
# v8: ``ix_fts`` virtual table (FTS5, porter unicode61) indexes live records' title, statement,
# conditions and applicability deterministically for keyword search.
# v9: adds strict ``ix_formal_package``, ``ix_formal_claim``, and ``ix_formal_edge`` tables plus
# reverse edge index ``ix_formal_edge_target``, and indexes live formal claims/packages in ``ix_fts``.
INDEX_FORMAT: Final = "ar-knowledge-index/v9"

INDEX_DDL: Final[tuple[str, ...]] = (
    """
CREATE TABLE ix_meta (
  name TEXT PRIMARY KEY NOT NULL,
  value TEXT NOT NULL
) STRICT
""",
    """
CREATE TABLE ix_problem (
  path TEXT NOT NULL,
  detail TEXT NOT NULL
) STRICT
""",
    """
CREATE TABLE ix_record (
  id TEXT PRIMARY KEY NOT NULL,
  kind TEXT NOT NULL,
  path TEXT NOT NULL,
  revision INTEGER,
  status TEXT NOT NULL,
  state TEXT,
  writer_role TEXT,
  writer_harness TEXT,
  writer_model TEXT,
  document TEXT NOT NULL
) STRICT
""",
    """
CREATE TABLE ix_entry (
  id TEXT PRIMARY KEY NOT NULL,
  kind TEXT NOT NULL,
  invariant TEXT NOT NULL,
  path TEXT NOT NULL,
  sidecar TEXT NOT NULL,
  document TEXT NOT NULL
) STRICT
""",
    """
CREATE TABLE ix_member (
  family TEXT NOT NULL,
  invariant TEXT NOT NULL,
  PRIMARY KEY (family, invariant)
) STRICT
""",
    """
CREATE TABLE ix_route (
  family TEXT NOT NULL,
  route TEXT NOT NULL,
  PRIMARY KEY (family, route)
) STRICT
""",
    """
CREATE TABLE ix_link (
  source TEXT NOT NULL,
  source_kind TEXT NOT NULL,
  relation TEXT NOT NULL,
  target_kind TEXT NOT NULL,
  target TEXT NOT NULL,
  detail TEXT NOT NULL,
  origin_path TEXT NOT NULL
) STRICT
""",
    """
CREATE TABLE ix_history_row (
  id TEXT NOT NULL,
  owner TEXT NOT NULL,
  owner_kind TEXT NOT NULL,
  closed INTEGER NOT NULL,
  path TEXT NOT NULL,
  subject TEXT NOT NULL,
  disposition TEXT NOT NULL,
  document TEXT NOT NULL,
  PRIMARY KEY (path, id)
) STRICT
""",
    """
CREATE TABLE ix_revision (
  record TEXT NOT NULL,
  revision INTEGER NOT NULL,
  writer_role TEXT,
  writer_harness TEXT,
  writer_model TEXT,
  seat TEXT,
  reviewed INTEGER NOT NULL,
  consolidation TEXT,
  PRIMARY KEY (record, revision)
) STRICT
""",
    """
CREATE TABLE ix_formal_package (
  id TEXT PRIMARY KEY NOT NULL,
  path TEXT NOT NULL,
  revision INTEGER NOT NULL,
  status TEXT NOT NULL,
  title TEXT NOT NULL,
  engine TEXT NOT NULL,
  toolchain_resolution_id TEXT NOT NULL,
  entrypoint TEXT NOT NULL,
  latest_outcome TEXT,
  latest_resolution_id TEXT,
  latest_source_closure_sha256 TEXT,
  latest_emitted_bendtt_sha256 TEXT,
  latest_kernel_binary_sha256 TEXT,
  latest_negative_control_passed INTEGER,
  latest_executed_at TEXT,
  document TEXT NOT NULL
) STRICT
""",
    """
CREATE TABLE ix_formal_claim (
  id TEXT PRIMARY KEY NOT NULL,
  path TEXT NOT NULL,
  revision INTEGER NOT NULL,
  status TEXT NOT NULL,
  title TEXT NOT NULL,
  package_id TEXT NOT NULL,
  declaration_name TEXT NOT NULL,
  declaration_digest TEXT NOT NULL,
  target_id TEXT NOT NULL,
  target_revision INTEGER NOT NULL,
  has_exception INTEGER NOT NULL,
  document TEXT NOT NULL
) STRICT
""",
    """
CREATE TABLE ix_formal_edge (
  claim_id TEXT NOT NULL,
  relation TEXT NOT NULL,
  target_kind TEXT NOT NULL,
  target_id TEXT NOT NULL,
  PRIMARY KEY (claim_id, relation, target_kind, target_id)
) STRICT
""",
    "CREATE INDEX ix_entry_path ON ix_entry (path)",
    "CREATE INDEX ix_entry_invariant ON ix_entry (invariant)",
    "CREATE INDEX ix_member_invariant ON ix_member (invariant)",
    "CREATE INDEX ix_route_route ON ix_route (route)",
    "CREATE INDEX ix_link_target ON ix_link (target_kind, target)",
    "CREATE INDEX ix_link_source ON ix_link (source)",
    "CREATE INDEX ix_history_subject ON ix_history_row (subject)",
    "CREATE INDEX ix_history_owner ON ix_history_row (owner)",
    "CREATE INDEX ix_formal_edge_target ON ix_formal_edge (target_kind, target_id)",
    """
CREATE VIRTUAL TABLE ix_fts USING fts5(
  record_id UNINDEXED,
  kind UNINDEXED,
  title,
  statement,
  conditions,
  applicability,
  tokenize='porter unicode61'
)
""",
)
