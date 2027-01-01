"""SQLite ledger keyed by content hash.

Because the tool *renames* files, a filename-based "processed" list breaks on the
next loop. Keying on sha256 of file contents means a re-pulled SCAN0001.pdf (one-way
rclone re-download) is recognised as already processed and skipped, and identical
re-scans are deduped for free.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

# Lifecycle of a file in the ledger.
STATUS_PENDING = "pending"      # seen, not yet decided
STATUS_PROPOSED = "proposed"    # AI decided, awaiting apply
STATUS_APPLIED = "applied"      # moved into the library
STATUS_UNSORTED = "unsorted"    # low confidence / routed to _Unsorted
STATUS_ERROR = "error"          # extraction or AI failure

_BUF = 1024 * 1024


def hash_file(path: str | Path) -> str:
    """sha256 of file contents, streamed."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(_BUF):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class LedgerEntry:
    file_hash: str
    original_name: str
    status: str
    decision: dict = field(default_factory=dict)
    metadata: dict = field(default_factory=dict)
    new_path: str | None = None
    error: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0

    @property
    def decided(self) -> bool:
        return self.status in (STATUS_APPLIED, STATUS_PROPOSED, STATUS_UNSORTED)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    file_hash     TEXT PRIMARY KEY,
    original_name TEXT NOT NULL,
    status        TEXT NOT NULL,
    decision      TEXT NOT NULL DEFAULT '{}',
    metadata      TEXT NOT NULL DEFAULT '{}',
    new_path      TEXT,
    error         TEXT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(status);
CREATE TABLE IF NOT EXISTS hash_cache (
    path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, file_hash TEXT NOT NULL
);
"""


class Ledger:
    def __init__(self, db_path: str | Path, *, preview: bool = False):
        self.db_path = Path(db_path)
        if preview:
            self._conn = sqlite3.connect(":memory:")
            if self.db_path.is_file():
                uri = self.db_path.resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as source:
                    source.backup(self._conn)
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path))
        self._batch = False
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        # Older releases used "unsorted" for both pending and completed work.
        self._conn.execute(
            "UPDATE files SET status=CASE WHEN new_path IS NULL THEN ? ELSE ? END "
            "WHERE status=?", (STATUS_PROPOSED, STATUS_APPLIED, STATUS_UNSORTED)
        )
        self._conn.commit()

    @contextmanager
    def review_batch(self):
        """Commit decisions only after the review file was published."""
        self._batch = True
        try:
            with self._conn:
                yield
        finally:
            self._batch = False

    def forget(self, file_hash: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM files WHERE file_hash=?", (file_hash,))

    def scan_hash(self, path: Path) -> str:
        """Cache only stable files. Applying and undoing always hash the bytes."""
        def fingerprint():
            s = path.stat()
            return str((s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns))

        key, before = str(path.absolute()), fingerprint()
        row = self._conn.execute(
            "SELECT file_hash FROM hash_cache WHERE path=? AND fingerprint=?", (key, before)
        ).fetchone()
        if row:
            return row[0]
        digest = hash_file(path)
        if before != fingerprint():
            raise OSError("file changed while hashing")
        self._conn.execute("INSERT OR REPLACE INTO hash_cache VALUES (?,?,?)",
                           (key, before, digest))
        if not self._batch:
            self._conn.commit()
        return digest

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def get(self, file_hash: str) -> LedgerEntry | None:
        row = self._conn.execute(
            "SELECT * FROM files WHERE file_hash = ?", (file_hash,)
        ).fetchone()
        return _row_to_entry(row) if row else None

    def seen(self, file_hash: str) -> bool:
        """True if this content has already reached a terminal/decided state."""
        entry = self.get(file_hash)
        return entry is not None and entry.decided

    def upsert(self, entry: LedgerEntry) -> None:
        now = time.time()
        existing = self.get(entry.file_hash)
        created = existing.created_at if existing else now
        self._conn.execute(
            """
            INSERT INTO files
                (file_hash, original_name, status, decision, metadata, new_path,
                 error, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_hash) DO UPDATE SET
                original_name = excluded.original_name,
                status        = excluded.status,
                decision      = excluded.decision,
                metadata      = excluded.metadata,
                new_path      = excluded.new_path,
                error         = excluded.error,
                updated_at    = excluded.updated_at
            """,
            (
                entry.file_hash,
                entry.original_name,
                entry.status,
                json.dumps(entry.decision),
                json.dumps(entry.metadata),
                entry.new_path,
                entry.error,
                created,
                now,
            ),
        )
        if not self._batch:
            self._conn.commit()

    def by_status(self, status: str) -> list[LedgerEntry]:
        rows = self._conn.execute(
            "SELECT * FROM files WHERE status = ? ORDER BY updated_at", (status,)
        ).fetchall()
        return [_row_to_entry(r) for r in rows]

    def counts(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS n FROM files GROUP BY status"
        ).fetchall()
        return {r["status"]: r["n"] for r in rows}


def _row_to_entry(row: sqlite3.Row) -> LedgerEntry:
    return LedgerEntry(
        file_hash=row["file_hash"],
        original_name=row["original_name"],
        status=row["status"],
        decision=json.loads(row["decision"] or "{}"),
        metadata=json.loads(row["metadata"] or "{}"),
        new_path=row["new_path"],
        error=row["error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


@contextmanager
def open_ledger(db_path: str | Path, *, preview: bool = False) -> Iterator[Ledger]:
    ledger = Ledger(db_path, preview=preview)
    try:
        yield ledger
    finally:
        ledger.close()
