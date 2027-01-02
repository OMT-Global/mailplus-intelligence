"""Read-only daily activity and current work, from one local snapshot."""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import queue
from .classifier import LANE_RULES


def _instant(value: str | None) -> float | None:
    """SQLite CURRENT_TIMESTAMP is naive UTC. Review events carry offsets."""
    try:
        dt = datetime.fromisoformat(value)
        return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _reference(value: str) -> str:
    return value if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value) else "<redacted>"


def _arrivals(conn, bounds, limit):
    # Rank before filtering to avoid counting a later copy as new mail.
    groups = conn.execute("""
        WITH indexed AS (
            SELECT m.locator_export_id, m.created_at, m.sent_at,
                   row_number() OVER (
                       PARTITION BY b.account, m.message_id
                       ORDER BY instant(m.created_at), m.id
                   ) AS copy_number
            FROM messages m JOIN mailboxes b ON b.id = m.mailbox_id
        )
        SELECT d.lane, d.thread_key, count(*),
               sum(CASE WHEN instant(i.sent_at) < :start THEN 1 ELSE 0 END)
        FROM indexed i JOIN ingest_decisions d USING(locator_export_id)
        WHERE copy_number = 1 AND d.suppression_action != 'suppress'
          AND instant(i.created_at) >= :start AND instant(i.created_at) < :end
        GROUP BY d.lane, d.thread_key
        ORDER BY count(*) DESC, d.lane, d.thread_key
    """, bounds)
    lanes = {name for name, _ in LANE_RULES} | {"ignore_noise", "review_needed"}
    counts = Counter()
    details = []
    late = 0
    for lane, thread, amount, delayed in groups:
        lane = lane if lane in lanes else "unknown"
        counts[lane] += amount
        late += delayed
        if len(details) < limit:
            details.append(dict(lane=lane, thread=_reference(thread), count=amount, late=delayed))
    return dict(total=counts.total(), by_lane=dict(counts), late=late, groups=details)


def _freshness(conn, now):
    sources = conn.execute("""
        SELECT lower(source_name), instant(last_success_at)
        FROM sync_checkpoints WHERE lower(source_name) LIKE 'imap:%'
    """).fetchall()
    times = [stamp for _, stamp in sources if stamp is not None]
    names = {name for name, _ in sources}
    incomplete = "imap:inbox" not in names or not names.intersection(
        {"imap:sent", "imap:sent mail", "imap:sent items"}
    )
    stale = len(times) != len(sources) or any(not 0 <= now.timestamp() - stamp <= 86400 for stamp in times)
    return {
        "status": "missing" if not sources else "stale" if stale else "partial" if incomplete else "recent",
        "last_success": datetime.fromtimestamp(max(times), UTC).isoformat() if times else None,
        "incomplete": incomplete or stale,
    }


def _work(conn, now, addresses, limit):
    # The companion worklists are independently installable during rollout.
    digest = getattr(queue, "get_review_digest", None)
    if digest:
        pending = digest(conn, limit=limit)["total"]
    else:
        pending = conn.execute("""
            SELECT COUNT(*) FROM promotion_queue
            WHERE review_status IN ('candidate','review_needed','deferred','rollback_needed')
        """).fetchone()[0]
    work = {
        "as_of": now.isoformat(), "pending_reviews": pending,
        "confirmed": None, "suggested": None,
        "inspect": {"pending": "mpi queue list", "confirmed": "mpi queue inspect ID",
                    "suggested": "mpi followups --self ADDRESS"},
    }
    try:
        from .commitments import list_commitments
    except ModuleNotFoundError as exc:
        if exc.name != f"{__package__}.commitments":
            raise
    else:
        items = list_commitments(conn, as_of=now)
        active = [x for x in items if x["bucket"] in ("overdue", "due_soon", "open", "undated")]
        due = [x for x in active if x["bucket"] in ("overdue", "due_soon")]
        due.sort(key=lambda x: (x["due_date"], x["artifact_id"]))
        work["confirmed"] = {
            "total": len(active), "due": len(due),
            "items": [{"id": _reference(x["artifact_id"]), "due": x["due_date"]} for x in due[:limit]],
        }

    if addresses:
        try:
            from .followups import followups
        except ModuleNotFoundError as exc:
            if exc.name != f"{__package__}.followups":
                raise
        else:
            report = followups(conn, self_addresses=addresses, as_of=now, limit=limit)
            work["suggested"] = {"coverage": report["coverage"], "totals": report["totals"]}
    return work


def daily_brief(
    database: str | Path, day: str, timezone: str, addresses: list[str] | None = None,
    limit: int = 10, *, now: datetime | None = None,
) -> dict:
    """Snapshot a selected local day and current work, with an injectable clock."""
    if not 1 <= limit <= 100:
        raise ValueError("brief limit must be from 1 through 100")
    try:
        zone = ZoneInfo(timezone)
        selected = date.fromisoformat(day)
        if selected.isoformat() != day:
            raise ValueError
        start = datetime.combine(selected, time.min, zone)
        end = datetime.combine(selected + timedelta(days=1), time.min, zone)
        bounds = {"start": start.timestamp(), "end": end.timestamp()}
    except (ZoneInfoNotFoundError, ValueError, OverflowError):
        raise ValueError("use YYYY-MM-DD and a valid IANA time zone") from None
    if now is not None and now.utcoffset() is None:
        raise ValueError("brief clock requires a UTC offset")
    now = (now or datetime.now(UTC)).astimezone(zone)
    if database == ":memory:":
        raise ValueError("brief requires an existing local index (--db)")
    uri = Path(database).resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.create_function("instant", 1, _instant, deterministic=True)
            conn.execute("BEGIN")
            candidates = conn.execute("""
                SELECT count(*) FROM promotion_queue
                WHERE instant(queued_at) >= :start AND instant(queued_at) < :end
            """, bounds).fetchone()[0]
            events = dict(conn.execute("""
                SELECT new_status, count(*) FROM review_events
                WHERE instant(occurred_at) >= :start AND instant(occurred_at) < :end
                GROUP BY new_status ORDER BY new_status
            """, bounds))
            return {
                "activity": {
                    "start": start.isoformat(), "end_exclusive": end.isoformat(),
                    "arrivals": _arrivals(conn, bounds, limit), "candidates": candidates,
                    "review_events": sum(events.values()), "by_decision": events,
                },
                "current": _work(conn, now, addresses, limit),
                "coverage": _freshness(conn, now),
            }
    except sqlite3.DatabaseError:
        raise ValueError("brief requires an existing migrated review database (--db)") from None


def format_brief(report: dict) -> str:
    day, work, coverage = report["activity"], report["current"], report["coverage"]
    mail = day["arrivals"]
    lines = [
        f"Source coverage: {coverage['status']} (latest sync {coverage['last_success'] or 'unknown'})",
        f"Activity from {day['start']} until {day['end_exclusive']} (exclusive)",
        f"New mail: {mail['total']} ({mail['late']} late imports)",
    ]
    for item in mail["groups"]:
        lines.append(f"  {item['lane']}  {item['thread']}  {item['count']} message(s)")
    lines.extend([
        f"New candidates: {day['candidates']}   Review events: {day['review_events']}",
        f"Current work as of {work['as_of']}",
        f"Pending reviews: {work['pending_reviews']}   Inspect with mpi queue list",
    ])
    confirmed, suggested = work["confirmed"], work["suggested"]
    if confirmed is None:
        lines.append("Confirmed work unavailable")
    else:
        lines.append(f"Confirmed work: {confirmed['total']} ({confirmed['due']} due soon or overdue)")
        for item in confirmed["items"]:
            lines.append(f"  {item['due']}   mpi queue inspect {item['id']}")
    if suggested is None:
        lines.append("Suggested replies unavailable (requires mpi followups and --self)")
    else:
        totals = suggested["totals"]
        lines.append(f"Suggested replies ({suggested['coverage']}): incoming {totals['incoming']}, "
                     f"outgoing {totals['outgoing']}   Inspect with mpi followups --self ADDRESS")
    return "\n".join(lines)
