"""Single-account, per-mailbox checkpoint binding and optimistic progress checks."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path

from .live_adapter import LiveAdapterConfig, _parse_cursor
from .sync import SyncBatch, SyncResult, run_sync_batch


@dataclass(frozen=True)
class Binding:
    identity: str
    cursor: str = ""
    revision: int = 0


def verify_index(database: str, *, resume: bool) -> None:
    """Keep incompatible existing indexes out of the CLI's automatic migration path."""

    path = Path(database)
    if database == ":memory:" or not path.is_file() or path.stat().st_size == 0:
        if resume:
            raise ValueError("No persistent checkpoint. Start a first sync with --db and without --resume.")
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"sync_checkpoints", "messages", "promotion_queue", "ingest_decisions", "message_locator_history"}
        if conn.execute("PRAGMA user_version").fetchone()[0] < 6 or not required <= tables:
            raise ValueError("Incompatible index. Preserve this database and reindex in a new --db.")


def read_binding(conn: sqlite3.Connection, config: LiveAdapterConfig) -> Binding:
    # Exclude the password so rotating it does not require a new index.
    account = [config.host.casefold(), config.port, config.user]
    identity = hashlib.sha256(json.dumps(account).encode()).hexdigest()
    source = f"imap:{config.mailbox}"
    checkpoints = dict(conn.execute(
        "SELECT source_name, cursor FROM sync_checkpoints WHERE source_name GLOB 'imap:*'"
    ))
    prefix = "imap:"
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='imap_binding'").fetchone():
        current = None
        for name, owner, cursor, revision in conn.execute(
            "SELECT source_name, identity, cursor, revision FROM imap_binding"
        ):
            if owner != identity or not cursor or checkpoints.pop(name, None) != cursor:
                raise ValueError("IMAP source or checkpoint mismatch. Verify configuration or reindex in a new --db.")
            prefix = source + ":"
            if name == source:
                _parse_cursor(cursor)
                current = Binding(identity, cursor, revision)
        if current and not checkpoints:
            return current
    if checkpoints or conn.execute("""
        SELECT 1 FROM messages WHERE substr(locator_export_id, 1, length(?)) = ?
        UNION ALL
        SELECT 1 FROM promotion_queue, json_each(source_locators)
        WHERE substr(value, 1, length(?)) = ?
        LIMIT 1
    """, (prefix, prefix, prefix, prefix)).fetchone():
        raise ValueError("Unbound IMAP history. Preserve this database and reindex in a new --db.")
    return Binding(identity)


def apply_page(
    conn: sqlite3.Connection, config: LiveAdapterConfig, binding: Binding,
    batch: SyncBatch, *, dry_run: bool,
) -> tuple[SyncResult, Binding]:
    if batch.source_name != f"imap:{config.mailbox}":
        raise ValueError("IMAP source changed. Verify configuration before retrying.")
    validity, uid = _parse_cursor(batch.cursor)
    previous_validity, previous_uid = _parse_cursor(binding.cursor)
    if previous_validity and validity != previous_validity:
        raise ValueError("IMAP UIDVALIDITY changed. Preserve this database and reindex in a new --db.")
    if dry_run:
        return run_sync_batch(conn, batch, dry_run=True), binding

    # No write lock during network I/O. Compare again under the writer lock
    # so an overlapping run cannot overwrite a newer checkpoint or metadata.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if read_binding(conn, config) != binding:
            raise ValueError("IMAP progress changed concurrently. Retry with --resume.")
        # Explicit replay may reindex older UIDs but cannot rewind progress.
        watermark = binding.cursor if uid < previous_uid else batch.cursor
        result = run_sync_batch(conn, replace(batch, cursor=watermark), commit=False)
        if not result.success:
            return result, binding
        conn.execute("""
            CREATE TABLE IF NOT EXISTS imap_binding (
                source_name TEXT PRIMARY KEY, identity TEXT NOT NULL,
                cursor TEXT NOT NULL, revision INTEGER NOT NULL
            )
        """)
        conn.execute("""
            INSERT INTO imap_binding VALUES (?, ?, ?, ?)
            ON CONFLICT(source_name) DO UPDATE SET cursor=excluded.cursor, revision=excluded.revision
        """, (batch.source_name, binding.identity, watermark, binding.revision + 1))
    return (
        replace(result, cursor=batch.cursor, committed=True, checkpoint_advanced=True),
        Binding(binding.identity, watermark, binding.revision + 1),
    )
