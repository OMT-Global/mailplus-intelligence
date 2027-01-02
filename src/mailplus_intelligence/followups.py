"""Local, metadata-only suggestions from indexed two-way correspondence."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from itertools import groupby


_ADDRESS = re.compile(r"[^\s@<>,]+@[^\s@<>,]+")


def _utc(value: str) -> datetime:
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("A UTC offset is required.")
    return instant.astimezone(timezone.utc)


def _reference(value: str) -> str:
    if re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", value):
        return value
    return "ref-" + hashlib.sha256(value.encode()).hexdigest()[:16]


def _coverage(conn: sqlite3.Connection, now: datetime) -> tuple[str, list[str]]:
    stamps = {}
    for source, stamp in conn.execute("SELECT source_name, last_success_at FROM sync_checkpoints"):
        folder = source.casefold()
        if folder in {"imap:inbox", "imap:sent", "imap:sent items", "imap:sent mail"} and stamp:
            try:
                instant = _utc(stamp)
            except ValueError:
                continue
            if instant <= now:
                role = "Inbox" if folder == "imap:inbox" else "Sent"
                stamps[role] = max(stamps.get(role, instant), instant)
    missing = [folder for folder in ("Inbox", "Sent") if folder not in stamps]
    if missing:
        return "partial", ["Suggestions withheld pending coverage of " + " and ".join(missing) + "."]
    if now - min(stamps.values()) > timedelta(hours=24):
        return "stale", ["Inbox or Sent was last synced more than 24 hours ago. Check for later replies."]
    return "current", []


_MESSAGES = """
    SELECT m.id, m.message_id, m.locator_export_id, m.sent_at, m.subject,
           t.thread_key, d.thread_confidence, mp.role, p.email
    FROM messages m
    JOIN threads t ON t.id = m.thread_id
    JOIN ingest_decisions d ON d.locator_export_id = m.locator_export_id AND d.thread_key = t.thread_key
    JOIN message_participants mp ON mp.message_id = m.id
    JOIN participants p ON p.id = mp.participant_id
    WHERE d.suppression_action = 'allow' AND d.source_state = 'present' AND d.lane != 'ignore_noise'
    ORDER BY m.locator_export_id
"""


def followups(
    connection: sqlite3.Connection, *, self_addresses: list[str], as_of: datetime,
    min_age_hours: int = 24, limit: int = 20,
) -> dict:
    """Return bounded suggestions and full counts without changing the index."""
    mine = {address.strip().casefold() for address in self_addresses}
    if not mine or any(not _ADDRESS.fullmatch(email) for email in mine):
        raise ValueError("Provide a complete email address with each --self.")
    if (type(limit) is not int or type(min_age_hours) is not int
            or not 1 <= limit <= 200 or not 0 <= min_age_hours <= 87600):
        raise ValueError("Use a limit from 1 to 200 and an age from 0 to 87600 hours.")
    if as_of.tzinfo is None:
        raise ValueError("--as-of needs a UTC offset.")
    now = as_of.astimezone(timezone.utc)
    coverage, warnings = _coverage(connection, now)
    warnings.append("Check the original thread. Checkpoints cannot establish complete mail history.")
    report = {
        "as_of": now.isoformat(), "coverage": coverage, "warnings": warnings,
        "incoming": [], "outgoing": [], "totals": {"incoming": 0, "outgoing": 0},
    }
    if coverage == "partial":
        return report
    if connection.execute("SELECT COUNT(DISTINCT account) FROM mailboxes").fetchone()[0] > 1:
        report["coverage"] = "partial"
        warnings.append("Suggestions withheld because the index contains multiple accounts.")
        return report
    if connection.execute("""
        SELECT 1 FROM messages m LEFT JOIN threads t ON t.id = m.thread_id
        LEFT JOIN ingest_decisions d ON d.locator_export_id = m.locator_export_id
        WHERE t.thread_key IS NULL OR d.thread_key IS NOT t.thread_key LIMIT 1
    """).fetchone():
        report["coverage"] = "partial"
        warnings.append("Some messages lack a matching thread decision and were excluded.")

    latest = {}
    seen = set()
    ambiguous = set()
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    for _, participants in groupby(cursor.execute(_MESSAGES), key=lambda row: row["id"]):
        rows = list(participants)
        row = rows[0]
        key = row["thread_key"]
        try:
            sent = _utc(row["sent_at"])
        except ValueError:
            ambiguous.add(key)
            continue
        if sent > now or row["message_id"] in seen:
            continue
        seen.add(row["message_id"])
        senders = {r["email"].strip().casefold() for r in rows if r["role"] == "from"}
        recipients = {r["email"].strip().casefold() for r in rows if r["role"] == "to"}
        if (len(senders) != 1 or len(recipients) != 1
                or any(not _ADDRESS.fullmatch(address) for address in senders | recipients)):
            ambiguous.add(key)
            continue
        sender = next(iter(senders))
        if sender.split("@")[0] in {"no-reply", "noreply", "do-not-reply", "mailer-daemon"}:
            continue
        if row["subject"].strip().casefold().startswith(
            ("automatic reply", "auto-reply", "auto reply", "autoreply", "out of office")
        ):
            continue
        if (sender in mine) == bool(recipients & mine):
            continue
        if any(r["role"] in ("cc", "bcc") for r in rows):
            ambiguous.add(key)
        direction = "outgoing" if sender in mine else "incoming"
        # Equal instants are ordered by stable locator for reproducible inspection.
        if key in latest and sent <= latest[key][0]:
            if sent == latest[key][0]:
                ambiguous.add(key)
            continue
        latest[key] = (sent, direction, row["locator_export_id"], row["thread_confidence"])

    if ambiguous:
        warnings.append("Some messages had ambiguous recipients, timestamps or ordering. Verify the conversation.")
    for key, (sent, direction, locator, confidence) in sorted(latest.items(), key=lambda pair: (pair[1][0], pair[0])):
        age = (now - sent) // timedelta(hours=1)
        if age < min_age_hours:
            continue
        report["totals"][direction] += 1
        if len(report[direction]) >= limit:
            continue
        notes = []
        if confidence != "high":
            notes.append("Uncertain thread link.")
        if key in ambiguous:
            notes.append("Ambiguous exchange. Inspect recipients and timestamps.")
        report[direction].append({
            "thread_key": _reference(key), "locator": _reference(locator), "age_hours": age,
            "direction": direction, "warnings": notes,
            "reason": "Last direct message was to you." if direction == "incoming" else "Last direct message was from you.",
        })
    return report
