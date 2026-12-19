"""Deterministic extraction pipeline for selected high-value mail (#6).

Generates thread summaries, obligation candidates, and entity update candidates
from classified metadata only — no raw body required.
Outputs conform to the semantic artifact contract (semantic_contract.py).
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from .classifier import classify_metadata
from .semantic_contract import MAX_SOURCE_MESSAGE_IDS, SemanticArtifact
from .source_fetch import minimize_source_text
from .threading import ReconstructedThread


EXTRACTION_LANES = frozenset({
    "vip", "project", "admin", "financial", "travel", "legal",
})

OBLIGATION_SUBJECT_TOKENS = (
    "follow-up",
    "action required",
    "please confirm",
    "please review",
    "deadline",
    "due by",
    "reminder",
    "need your",
    "sign",
    "approve",
    "nda",
    "contract",
    "invoice",
)

EVENT_SUBJECT_TOKENS = (
    "flight",
    "hotel",
    "rental car",
    "itinerary",
    "booking",
    "reservation",
    "confirmation",
    "invoice",
    "payment",
    "statement",
    "billing",
    "filing",
    "settlement",
)

DETERMINISTIC_EXTRACTOR_VERSION = "metadata-extractor-v1"
DETERMINISTIC_RULE_VERSION = "metadata-rules-v1"

# Retain the public name while making every extraction result use the single
# canonical immutable envelope.
ExtractionCandidate = SemanticArtifact


def extract_from_thread(
    thread: ReconstructedThread,
    messages: list[dict[str, Any]],
) -> list[ExtractionCandidate]:
    """Run deterministic extraction for one reconstructed thread.

    Returns a list of candidates (may be empty if the thread is suppressed).
    """
    thread_messages = [
        m for m in messages if m["fixture_id"] in thread.message_fixture_ids
    ]
    if not thread_messages:
        return []

    representative = thread_messages[0]
    classification = classify_metadata(
        str(representative.get("subject", "")),
        str(representative.get("from", "")),
    )

    if not classification.extraction_allowed or classification.lane not in EXTRACTION_LANES:
        return []

    candidates: list[ExtractionCandidate] = []

    summary_candidate = _build_thread_summary(thread, thread_messages, classification.lane)
    candidates.append(summary_candidate)

    obligation = _try_obligation(thread, thread_messages)
    if obligation:
        candidates.append(obligation)

    event = _try_event(thread, thread_messages, classification.lane)
    if event:
        candidates.append(event)

    return candidates


def extract_indexed_thread(
    connection: sqlite3.Connection, thread_key: str,
) -> list[ExtractionCandidate]:
    """Use only the saved, matching per-message decisions from the index."""
    rows = connection.execute(
        """
        SELECT m.message_id, m.subject, m.locator_export_id, p.email,
               d.lane, d.thread_confidence
        FROM threads t
        JOIN messages m ON m.thread_id = t.id
        JOIN ingest_decisions d ON d.locator_export_id = m.locator_export_id
                               AND d.thread_key = t.thread_key
        JOIN message_participants mp ON mp.message_id = m.id AND mp.role = 'from'
        JOIN participants p ON p.id = mp.participant_id
        WHERE t.thread_key = ? AND d.source_state = 'present'
          AND d.suppression_action = 'allow' AND d.extraction_eligible = 1
        ORDER BY m.sent_at, m.locator_export_id
        LIMIT ?
        """,
        (thread_key, MAX_SOURCE_MESSAGE_IDS + 1),
    ).fetchall()
    if not rows:
        if not connection.execute("SELECT 1 FROM threads WHERE thread_key = ?", (thread_key,)).fetchone():
            raise ValueError("thread not found in the local index")
        return []
    if len(rows) > MAX_SOURCE_MESSAGE_IDS:
        raise ValueError("too many eligible messages for a single evidence-backed summary")
    if any(row["lane"] not in EXTRACTION_LANES for row in rows):
        raise ValueError("invalid extraction lane in saved decisions")

    messages = [
        {
            "message_id": row["message_id"],
            "subject": minimize_source_text(row["subject"]),
            "from": minimize_source_text(row["email"]),
            "locator": {"export_id": row["locator_export_id"]},
            "lane": row["lane"],
        }
        for row in rows
    ]
    confidence_order = ("review-needed", "low", "medium", "high")
    thread = ReconstructedThread(
        thread_id=thread_key,
        message_fixture_ids=tuple(row["locator_export_id"] for row in rows),
        confidence=min((row["thread_confidence"] for row in rows), key=confidence_order.index),
        basis=("ingest_decisions",),
    )
    candidates = (
        _build_thread_summary(thread, messages, messages[0]["lane"], indexed=True),
        _try_obligation(thread, messages),
        _try_event(thread, messages),
    )
    return [SemanticArtifact.from_value(item) for item in candidates if item is not None]


def extract_from_corpus(
    threads: tuple[ReconstructedThread, ...],
    messages: list[dict[str, Any]] | tuple[dict[str, Any], ...],
) -> list[ExtractionCandidate]:
    """Extract candidates from all threads in a corpus."""
    all_candidates: list[ExtractionCandidate] = []
    msg_list = list(messages)
    for thread in threads:
        all_candidates.extend(extract_from_thread(thread, msg_list))
    return all_candidates


def _locators(thread_messages: list[dict[str, Any]]) -> tuple[str, ...]:
    return tuple(
        str(m["locator"].get("export_id", ""))
        for m in thread_messages
        if m.get("locator", {}).get("export_id")
    )


def _message_ids(thread_messages: list[dict[str, Any]]) -> tuple[str, ...]:
    return tuple(str(m["message_id"]) for m in thread_messages if m.get("message_id"))


def _build_thread_summary(
    thread: ReconstructedThread,
    thread_messages: list[dict[str, Any]],
    lane: str,
    *,
    indexed: bool = False,
) -> ExtractionCandidate:
    if indexed:
        # Preserve the saved order across processes, including hash seed changes.
        subjects = [thread_messages[0]["subject"]]
        senders = list(dict.fromkeys(m["from"] for m in thread_messages))
    else:
        subjects = list({str(m.get("subject", "")) for m in thread_messages})
        senders = list({str(m.get("from", "")) for m in thread_messages})
    count = len(thread_messages)
    subject_str = subjects[0] if subjects else "(no subject)"
    sender_str = ", ".join(senders[:3])
    summary = (
        f"{lane.upper()} thread '{subject_str}' — {count} message(s) between {sender_str}. "
        f"Thread confidence: {thread.confidence}."
    )
    locs = _locators(thread_messages)
    return ExtractionCandidate(
        artifact_id=str(uuid.uuid5(uuid.NAMESPACE_DNS, f"summary:{thread.thread_id}")),
        artifact_type="thread_summary",
        source_thread_key=thread.thread_id,
        source_message_ids=_message_ids(thread_messages),
        source_locators=locs,
        evidence_refs=locs,
        summary=summary,
        confidence="high" if thread.confidence == "high" else "medium",
        review_status="candidate",
        provenance="deterministic",
        extractor_version=DETERMINISTIC_EXTRACTOR_VERSION,
        model_version=None,
        rule_version=DETERMINISTIC_RULE_VERSION,
        created_at=_utc_now(),
    )


def _try_obligation(
    thread: ReconstructedThread,
    thread_messages: list[dict[str, Any]],
) -> ExtractionCandidate | None:
    for msg in thread_messages:
        subject = str(msg.get("subject", "")).lower()
        if any(token in subject for token in OBLIGATION_SUBJECT_TOKENS):
            locs = _locators([msg])
            return ExtractionCandidate(
                artifact_id=str(uuid.uuid5(uuid.NAMESPACE_DNS, f"obligation:{msg['message_id']}")),
                artifact_type="obligation",
                source_thread_key=thread.thread_id,
                source_message_ids=(str(msg["message_id"]),),
                source_locators=locs,
                evidence_refs=locs,
                summary=f"Possible commitment or action item: '{msg.get('subject', '')}' from {msg.get('from', '?')}.",
                confidence="low",
                review_status="review_needed",
                provenance="deterministic",
                extractor_version=DETERMINISTIC_EXTRACTOR_VERSION,
                model_version=None,
                rule_version=DETERMINISTIC_RULE_VERSION,
                created_at=_utc_now(),
            )
    return None


def _try_event(
    thread: ReconstructedThread,
    thread_messages: list[dict[str, Any]],
    fixture_lane: str | None = None,
) -> ExtractionCandidate | None:
    for msg in thread_messages:
        lane = fixture_lane or msg["lane"]
        if lane not in {"travel", "financial", "legal"}:
            continue
        subject = str(msg.get("subject", "")).lower()
        if any(token in subject for token in EVENT_SUBJECT_TOKENS):
            locs = _locators([msg])
            return ExtractionCandidate(
                artifact_id=str(uuid.uuid5(uuid.NAMESPACE_DNS, f"event:{msg['message_id']}")),
                artifact_type="event",
                source_thread_key=thread.thread_id,
                source_message_ids=(str(msg["message_id"]),),
                source_locators=locs,
                evidence_refs=locs,
                summary=f"{lane.capitalize()} event: '{msg.get('subject', '')}' from {msg.get('from', '?')}.",
                confidence="medium",
                review_status="candidate",
                provenance="deterministic",
                extractor_version=DETERMINISTIC_EXTRACTOR_VERSION,
                model_version=None,
                rule_version=DETERMINISTIC_RULE_VERSION,
                created_at=_utc_now(),
            )
    return None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()
