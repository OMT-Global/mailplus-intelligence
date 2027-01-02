"""Operator-confirmed local commitments. The event log is the only task state."""

from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, timezone

from .exporters import _current_export_item
from .queue import _owned_transaction, get_item


def _initialize(conn: sqlite3.Connection) -> None:
    # Additive and transactional. Do not advance the index schema version.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS commitment_events (
            artifact_id TEXT NOT NULL REFERENCES promotion_queue(artifact_id),
            revision INTEGER NOT NULL CHECK (revision > 0),
            source_revision INTEGER NOT NULL,
            review_event_id TEXT NOT NULL REFERENCES review_events(event_id),
            owner TEXT NOT NULL,
            due_date TEXT,
            action TEXT NOT NULL CHECK (action IN ('confirm','complete','dismiss','defer','reopen')),
            until_date TEXT,
            occurred_at TEXT NOT NULL,
            PRIMARY KEY (artifact_id, revision)
        )
    """)
    for operation in ("UPDATE", "DELETE"):
        conn.execute(f"""
            CREATE TRIGGER IF NOT EXISTS commitments_no_{operation}
            BEFORE {operation} ON commitment_events
            BEGIN SELECT RAISE(ABORT, 'commitment history is append-only'); END
        """)


def _exists(conn):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='commitment_events'"
    ).fetchone() is not None


def _day(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError("expected a date in YYYY-MM-DD format") from None
    if parsed.isoformat() != value:
        raise ValueError("expected a date in YYYY-MM-DD format")
    return parsed


def history(conn: sqlite3.Connection, artifact_id: str) -> list[dict]:
    if not _exists(conn):
        return []
    return [dict(row) for row in conn.execute(
        "SELECT * FROM commitment_events WHERE artifact_id = ? ORDER BY revision",
        (artifact_id,),
    )]


def record_action(
    conn: sqlite3.Connection, artifact_id: str, action: str, *, expected_revision: int,
    source_revision: int | None = None, owner: str | None = None,
    due_date: str | None = None, until_date: str | None = None,
) -> dict:
    """Check the queue snapshot and task revision under the same write lock."""
    with _owned_transaction(conn, "record commitment"):
        item = get_item(conn, artifact_id)
        if item is None or item.artifact_type != "obligation":
            raise ValueError("a reviewed obligation is required")
        _current_export_item(conn, item)  # validates immutable evidence and latest event
        _initialize(conn)
        row = conn.execute(
            "SELECT * FROM commitment_events WHERE artifact_id = ? ORDER BY revision DESC LIMIT 1",
            (artifact_id,),
        ).fetchone()
        previous = dict(row) if row else None
        revision = previous["revision"] if previous else 0
        if action == "confirm":
            if source_revision != item.revision:
                raise ValueError("stale source revision, inspect the obligation again")
            if not owner or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@+-]{0,127}", owner):
                raise ValueError("supply a short owner alias without spaces")
            if due_date is not None:
                _day(due_date)
            if previous and previous["source_revision"] == source_revision:
                if previous["owner"] == owner and previous["due_date"] == due_date:
                    return previous  # replay must never reopen completed work
                raise ValueError("this review revision was already confirmed with different details")
        else:
            if not previous:
                raise ValueError("confirm the obligation first")
            if previous["review_event_id"] != item.latest_review_event_id:
                raise ValueError("source changed, inspect and confirm the new revision")
            owner, due_date = previous["owner"], previous["due_date"]
        if expected_revision != revision:
            raise ValueError("stale commitment revision, inspect history again")
        if action == "defer":
            if not until_date or _day(until_date) <= datetime.now(timezone.utc).date():
                raise ValueError("deferral requires a future UTC date")
        elif until_date is not None:
            raise ValueError("only deferral accepts an until date")
        if previous and action != "confirm":
            if previous["action"] == action and previous["until_date"] == until_date:
                return previous
            closed = previous["action"] in {"complete", "dismiss"}
            if closed and action != "reopen":
                raise ValueError("reopen closed work before changing it")
            if action == "reopen" and not closed and previous["action"] != "defer":
                raise ValueError("commitment is already open")
        event = dict(
            artifact_id=artifact_id, revision=revision + 1, source_revision=item.revision,
            review_event_id=item.latest_review_event_id, owner=owner, due_date=due_date,
            action=action, until_date=until_date, occurred_at=datetime.now(timezone.utc).isoformat(),
        )
        conn.execute("""
            INSERT INTO commitment_events
              (artifact_id, revision, source_revision, review_event_id, owner,
               due_date, action, until_date, occurred_at)
            VALUES (:artifact_id, :revision, :source_revision, :review_event_id, :owner,
                    :due_date, :action, :until_date, :occurred_at)
        """, event)
        return event


def _bucket(event, today):
    if event["action"] in {"complete", "dismiss"}:
        return "completed" if event["action"] == "complete" else "dismissed"
    if event["until_date"] and _day(event["until_date"]) > today:
        return "deferred"
    if not event["due_date"]:
        return "undated"
    days = (_day(event["due_date"]) - today).days
    return "overdue" if days < 0 else "due_soon" if days <= 7 else "open"


def list_commitments(conn: sqlite3.Connection, *, as_of: datetime) -> list[dict]:
    """Group latest actions by the date at the supplied offset, without writing."""
    if as_of.utcoffset() is None:
        raise ValueError("as-of requires an explicit UTC offset")
    if not _exists(conn):
        return []
    rows = conn.execute("""
        SELECT e.*, q.review_status, q.revision AS current_revision,
               r.event_id AS current_event
        FROM commitment_events e LEFT JOIN promotion_queue q USING (artifact_id)
        LEFT JOIN review_events r ON r.artifact_id = e.artifact_id
            AND r.event_id = q.latest_review_event_id
            AND r.artifact_revision = q.revision AND r.new_status = q.review_status
            AND r.reviewer_identity = q.reviewer_identity
            AND r.reviewer_notes IS q.reviewer_notes
            AND r.corrected_summary IS q.corrected_summary
            AND r.occurred_at = q.decided_at
            AND NOT EXISTS (
                SELECT 1 FROM review_events newer WHERE newer.artifact_id = r.artifact_id
                AND newer.artifact_revision > r.artifact_revision
            )
        WHERE e.revision = (SELECT MAX(revision) FROM commitment_events c
                            WHERE c.artifact_id = e.artifact_id)
        ORDER BY e.due_date, e.artifact_id
    """)
    results = []
    for row in rows:
        current = (row["review_status"] in {"approved", "corrected"}
                   and row["source_revision"] == row["current_revision"]
                   and row["review_event_id"] == row["current_event"])
        event = dict(row)
        event["bucket"] = _bucket(row, as_of.date()) if current else "reconcile"
        event["inspect"] = f"mpi queue inspect {row['artifact_id']}"
        results.append(event)
    return sorted(results, key=lambda event: BUCKETS.index(event["bucket"]))


BUCKETS = ("reconcile", "overdue", "due_soon", "open", "undated", "deferred", "completed", "dismissed")
