"""On-demand correspondence briefs from local metadata and reviewed evidence."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timezone
from email.utils import getaddresses
from itertools import groupby

from .exporters import ExportEligibilityError, _current_export_item
from .queue import get_item


def _address(value: str) -> str:
    if "\n" in value or "\r" in value:
        return ""
    pairs = getaddresses([value]) if "<" in value else [("", value)]
    if len(pairs) != 1:
        return ""
    address = pairs[0][1].strip().lower()
    local, _, domain = address.partition("@")
    if not local or not domain or "@" in domain or any(c.isspace() or c in "<>,;" for c in address):
        return ""
    return address


def _reviewed(conn, evidence, limit):
    """Require every cited locator and message in this window, even on shared threads."""
    results = []
    rows = conn.execute("""
        SELECT artifact_id, source_thread_key FROM promotion_queue
        WHERE artifact_type IN ('thread_summary', 'decision')
          AND review_status IN ('approved', 'corrected')
        ORDER BY decided_at DESC, artifact_id
    """)
    threads = {thread for _, thread in evidence.values() if thread}
    for row in rows:
        if row["source_thread_key"] not in threads:
            continue
        snapshot = get_item(conn, row["artifact_id"])
        if snapshot is None:
            continue
        try:
            item = _current_export_item(conn, snapshot)
        except ExportEligibilityError:
            continue
        locators = set()
        for ref in item.source_locators:
            if isinstance(ref, str):
                locators.add(ref)
            else:
                locators.update(ref[k] for k in ("locator_export_id", "export_id") if k in ref)
        sources = {(message_id, item.source_thread_key) for message_id in item.source_message_ids}
        if {evidence.get(key) for key in locators} != sources:
            continue
        if not set(item.evidence_refs) <= locators | set(item.source_message_ids) | {"subject"}:
            continue
        summary = item.corrected_summary if item.review_status == "corrected" else item.summary
        if not summary or not summary.strip():
            continue
        results.append({
            "artifact_id": item.artifact_id, "revision": item.revision,
            "type": item.artifact_type, "summary": summary, "thread_key": item.source_thread_key,
        })
        if len(results) == limit:
            break
    return results


def contact_brief(conn: sqlite3.Connection, address: str, *, aliases=(), me=(),
                  date_from=None, date_to=None, limit=10) -> dict:
    """Deduplicate indexed copies in each account before limiting the timeline."""
    selected = {_address(value) for value in (address, *aliases)}
    operator = {_address(value) for value in me}
    if "" in selected | operator or selected & operator:
        raise ValueError("supply distinct full contact and operator addresses")
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    start = date.fromisoformat(date_from) if date_from else date.min
    end = date.fromisoformat(date_to) if date_to else date.max
    if end < start:
        raise ValueError("date window ends before it starts")

    # Only fetch participant rows for exact matches. No LIKE patterns or name search.
    conn.create_function("contact_match", 1, lambda email: _address(email) in selected)
    rows = conn.execute("""
        SELECT m.id, m.message_id, m.sent_at, m.locator_export_id, t.thread_key,
               b.account, mp.role, p.email, d.source_state
        FROM messages m JOIN mailboxes b ON b.id = m.mailbox_id
        JOIN message_participants mp ON mp.message_id = m.id
        JOIN participants p ON p.id = mp.participant_id
        LEFT JOIN threads t ON t.id = m.thread_id
        LEFT JOIN ingest_decisions d ON d.locator_export_id = m.locator_export_id
        WHERE m.id IN (
            SELECT x.message_id FROM message_participants x
            JOIN participants a ON a.id = x.participant_id WHERE contact_match(a.email)
        )
        ORDER BY m.id
    """)
    messages, evidence = {}, {}
    gaps = {"Indexed mail only. Conversation counts use current thread keys and may include split threads."}
    for _, group in groupby(rows, key=lambda row: row["id"]):
        participants = list(group)
        row = participants[0]
        if row["source_state"] in {"missing", "deleted"}:
            gaps.add("Unavailable messages were excluded.")
            continue
        try:
            stamp = datetime.fromisoformat(row["sent_at"])
            if stamp.tzinfo is None:
                raise ValueError
            stamp = stamp.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            gaps.add("Messages without reliable timestamps were excluded.")
            continue
        if not start <= stamp.date() <= end:
            continue
        own = operator or {_address(row["account"])} - {"", *selected}
        senders = {_address(p["email"]) for p in participants if p["role"] == "from"}
        recipients = {_address(p["email"]) for p in participants if p["role"] != "from"}
        direction = "unknown"
        if len(senders) == 1:
            if senders & selected and recipients & own:
                direction = "inbound"
            elif senders & own and recipients & selected:
                direction = "outbound"
        key = (row["account"], row["message_id"])
        locator = row["locator_export_id"]
        evidence[locator] = (row["message_id"], row["thread_key"])
        exchange = {
            "sent_at": stamp.isoformat(timespec="microseconds"), "direction": direction,
            "message_id": row["message_id"], "thread_key": row["thread_key"], "locator": locator,
        }
        if key in messages:
            other = messages[key]
            if any(exchange[k] != other[k] for k in ("thread_key", "sent_at", "direction")):
                gaps.add("Some mailbox copies disagree. Their direction is uncertain.")
                exchange["direction"] = other["direction"] = "unknown"
            if other["locator"] < locator:
                continue
        messages[key] = exchange

    history = sorted(messages.values(), key=lambda m: (m["sent_at"], m["locator"]), reverse=True)
    if any(m["direction"] == "unknown" for m in history):
        gaps.add("Some directions are unknown. Supply --me when the indexed account is not an address.")
    if any(not m["thread_key"] for m in history):
        gaps.add("Messages without a thread key are excluded from conversation counts.")
    return {
        "message_count": len(history),
        "conversation_count": len({(key[0], m["thread_key"]) for key, m in messages.items() if m["thread_key"]}),
        "first_contact": history[-1]["sent_at"] if history else None,
        "last_contact": history[0]["sent_at"] if history else None,
        "last_inbound": next((m for m in history if m["direction"] == "inbound"), None),
        "last_outbound": next((m for m in history if m["direction"] == "outbound"), None),
        "timeline": history[:limit], "reviewed": _reviewed(conn, evidence, limit),
        "coverage": sorted(gaps),
    }


def format_brief(report: dict) -> str:
    lines = [
        f"{report['message_count']} messages in {report['conversation_count']} indexed conversations",
        f"First contact {report['first_contact'] or 'unknown'}   Last contact {report['last_contact'] or 'unknown'}",
    ]
    for direction in ("inbound", "outbound"):
        last = report[f"last_{direction}"]
        detail = f"{last['sent_at']} [{last['locator']}]" if last else "unknown"
        lines.append(f"Last {direction} {detail}")
    for entry in report["timeline"]:
        lines.append(f"{entry['sent_at']} {entry['direction']} [{entry['thread_key']}] {entry['locator']}")
    for item in report["reviewed"]:
        lines.append(f"{item['type']} [{item['artifact_id']} r{item['revision']}] {item['summary']}")
    return "\n".join("".join(c if c.isprintable() else " " for c in line) for line in [*lines, *report["coverage"]])
