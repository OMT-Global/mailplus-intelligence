"""Account-scoped conversation links spanning metadata sync pages."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from dataclasses import replace

from .ingest import PreparedIngest


def _key(account: str, message_id: str) -> str:
    digest = hashlib.sha256(f"{account}\0{message_id}".encode()).hexdigest()
    return f"thread-{digest[:24]}"


# Traverse both directions, including children indexed before their parent.
# UNION deduplicates repeated IDs and breaks cycles. Never follow a subject.
_NEIGHBOURS = """
    WITH RECURSIVE linked(mid) AS (
        SELECT value FROM json_each(:seeds)
        UNION
        SELECT r.related_message_id FROM linked l
        JOIN messages m ON m.message_id = l.mid
        JOIN mailboxes b ON b.id = m.mailbox_id AND b.account = :account
        JOIN message_relationships r ON r.message_id = m.id
        UNION
        SELECT m.message_id FROM linked l
        JOIN message_relationships r ON r.related_message_id = l.mid
        JOIN messages m ON m.id = r.message_id
        JOIN mailboxes b ON b.id = m.mailbox_id AND b.account = :account
    )
    SELECT m.locator_export_id, m.message_id, t.thread_key, r.relationship, r.related_message_id
    FROM linked l JOIN messages m ON m.message_id = l.mid
    JOIN mailboxes b ON b.id = m.mailbox_id AND b.account = :account
    JOIN threads t ON t.id = m.thread_id
    LEFT JOIN message_relationships r ON r.message_id = m.id
    ORDER BY m.id, r.id
"""


def _links(connection, account, records):
    seeds = set()
    for record in records:
        seeds.add(record.message_id)
        seeds.update(record.references)
        if record.in_reply_to:
            seeds.add(record.in_reply_to)
    # Each physical copy supplies its own ordered references and direct parent.
    copies = {}
    for locator, mid, key, rel, target in connection.execute(
        _NEIGHBOURS, {"account": account, "seeds": json.dumps(sorted(seeds))}
    ):
        hint = None if re.fullmatch(r"thread-(?:[a-f0-9]{16}|[a-f0-9]{24})", key) else key
        _, _, refs, direct = copies.setdefault(locator, (mid, hint, [], []))
        if rel == "references":
            refs.append(target)
        elif rel == "in-reply-to":
            direct.append(target)
    for record in records:
        hint = record.thread_hint if record.thread_hint != record.message_id else None
        direct = [record.in_reply_to] if record.in_reply_to else []
        copies[record.locator_export_id] = (record.message_id, hint, record.references, direct)

    known = {mid for mid, *_ in copies.values()}
    parents = defaultdict(set)
    hints = defaultdict(set)
    ambiguous = set()
    for mid, hint, refs, direct in copies.values():
        if hint:
            hints[mid].add(hint)
        if direct and refs and direct[0] != refs[-1]:
            ambiguous.add(mid)
        # A later page may supply the missing immediate parent. Prefer the
        # nearest available ancestor, and reevaluate when that parent arrives.
        parent = next((ref for ref in reversed(direct or refs) if ref in known), None)
        if parent is None:
            parent = next((ref for ref in reversed(refs) if ref in known), None)
        if parent:
            parents[mid].add(parent)

    resolved = {}
    for locator, (mid, *_) in copies.items():
        root = mid
        path = set()
        while root not in resolved:
            if root in path or root in ambiguous or len(parents[root]) > 1 or len(hints[root]) > 1:
                resolved[root] = (_key(account, root), True)
                break
            path.add(root)
            parent = next(iter(parents[root]), None)
            if parent not in known:
                key = next(iter(hints[root]), _key(account, root))
                resolved[root] = (key, False)
                break
            root = parent
        key, conflict = resolved[root]
        for member in path:
            resolved[member] = (_key(account, member) if conflict else key, conflict)
        yield locator, resolved[mid]


def plan_conversations(connection: sqlite3.Connection, prepared: PreparedIngest):
    """Overlay incoming metadata so dry runs and replays use the same keys."""
    accounts = defaultdict(list)
    for record in prepared.mapper.records:
        accounts[record.locator_account].append(record)
    assignments = {}
    owners = {}
    for account, records in sorted(accounts.items()):
        for locator, (key, conflict) in _links(connection, account, records):
            if key not in owners:
                owner = connection.execute(
                    """SELECT b.account FROM threads t JOIN messages m ON m.thread_id = t.id
                       JOIN mailboxes b ON b.id = m.mailbox_id WHERE t.thread_key = ? LIMIT 1""",
                    (key,),
                ).fetchone()
                owners[key] = owner[0] if owner else account
            if owners[key] != account:
                key = _key(account, key)
            assignments[locator] = (key, conflict)
    normalized = tuple(
        replace(record, thread_hint=assignments[record.locator_export_id][0])
        for record in prepared.records
    )
    decisions = tuple(
        replace(decision, thread_key=assignments[decision.locator_export_id][0])
        for decision in prepared.decisions
    )
    return replace(prepared, records=normalized, decisions=decisions), assignments


def apply_conversations(connection: sqlite3.Connection, assignments: dict) -> None:
    """Move linked copies and decisions within the caller's checkpoint transaction."""
    for locator, (key, conflict) in assignments.items():
        connection.execute(
            """INSERT OR IGNORE INTO threads(thread_key, subject_normalized, confidence)
               SELECT ?, lower(subject), ? FROM messages WHERE locator_export_id = ?""",
            (key, "review-needed" if conflict else "high", locator),
        )
        connection.execute(
            """UPDATE messages SET thread_id = (SELECT id FROM threads WHERE thread_key = ?)
               WHERE locator_export_id = ? AND thread_id != (SELECT id FROM threads WHERE thread_key = ?)""",
            (key, locator, key),
        )
        connection.execute(
            """UPDATE ingest_decisions SET thread_key = ?,
                   thread_confidence = CASE WHEN ? THEN 'review-needed' ELSE thread_confidence END,
                   extraction_eligible = CASE WHEN ? THEN 0 ELSE extraction_eligible END
               WHERE locator_export_id = ? AND (thread_key != ? OR ?)""",
            (key, conflict, conflict, locator, key, conflict),
        )


def resolve_reviewed_key(connection: sqlite3.Connection, key: str) -> str:
    """Resolve a retired key only when preserved evidence has one current home."""
    if connection.execute(
        "SELECT 1 FROM threads t JOIN messages m ON m.thread_id=t.id WHERE thread_key=? LIMIT 1",
        (key,),
    ).fetchone():
        return key
    if not connection.execute(
        "SELECT 1 FROM pragma_table_info('promotion_queue') WHERE name='source_message_ids'"
    ).fetchone():
        return key
    rows = connection.execute(
        """SELECT DISTINCT t.thread_key FROM promotion_queue q
           JOIN json_each(q.source_locators) l
           JOIN messages m ON m.locator_export_id = CASE WHEN l.type = 'text' THEN l.value
              WHEN l.type = 'object' THEN coalesce(json_extract(l.value, '$.locator_export_id'),
                                                   json_extract(l.value, '$.export_id')) END
           JOIN threads t ON t.id = m.thread_id
           WHERE q.source_thread_key = ? AND m.message_id IN (SELECT value FROM json_each(q.source_message_ids))
           LIMIT 2""", (key,),
    ).fetchall()
    return rows[0][0] if len(rows) == 1 else key
