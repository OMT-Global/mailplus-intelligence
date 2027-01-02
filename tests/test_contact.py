"""Synthetic coverage for local contact briefs."""

import contextlib
import io
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from mailplus_intelligence.cli import main
from mailplus_intelligence.fixtures import load_metadata_fixture_corpus
from mailplus_intelligence.index_writer import write_index_records
from mailplus_intelligence.mapper import map_fixture_messages
from mailplus_intelligence.queue import decide, enqueue_candidate
from mailplus_intelligence.schema import apply_all_migrations
from mailplus_intelligence.sqlite import connect_sqlite


PERSON = "sam_a+work@example.test"
ME = "me@example.test"


class ContactTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "brief #1.db"
        self.conn = connect_sqlite(self.path)
        self.addCleanup(self.conn.close)
        apply_all_migrations(self.conn)
        corpus = load_metadata_fixture_corpus("fixtures/mailplus_metadata")
        self.template = map_fixture_messages(corpus.messages).records[0]

    def record(self, i, **changes):
        base = replace(
            self.template, message_id=f"<m{i}@example.test>", locator_export_id=f"loc-{i}",
            locator_uid=str(i), thread_hint="thread-a", locator_account=ME,
            sender=f"Sam <{PERSON.upper()}>", recipients=(ME,), cc=(),
            sent_at="2026-05-01T00:00:00Z",
        )
        return replace(base, **changes)

    def index(self, *records):
        result = write_index_records(self.conn, records)
        self.assertEqual(result.inserted, len(records), result.errors)

    def brief(self, *args, person=PERSON, text=False, rc=0):
        out, err = io.StringIO(), io.StringIO()
        command = ["contact", "brief", person, "--db", str(self.path), *args]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main(command if text else [*command, "--json"])
        self.assertEqual(status, rc, err.getvalue())
        if rc:
            self.assertFalse(json.loads(err.getvalue())["ok"])
            return
        return out.getvalue() if text else json.loads(out.getvalue())

    def test_exact_aliases_direction_duplicates_and_utc_window(self):
        self.index(
            self.record(1),
            self.record(2, message_id="<m1@example.test>", folder_path="Archive", locator_folder="Archive"),
            self.record(3, sender=ME, recipients=(PERSON, PERSON), cc=(PERSON,),
                        sent_at="2026-05-02T01:00:00+02:00"),
            self.record(4, sender="samXa+work@example.test"),
            self.record(5, sender="other@example.test", cc=("alias@example.test",),
                        thread_hint="thread-b", sent_at="2026-05-03T00:00:00Z"),
            self.record(6, sender="extra" + PERSON),
        )
        before = list(self.conn.iterdump())
        report = self.brief("--alias", "alias@example.test", "--limit", "1")
        self.assertEqual(report["message_count"], 3)
        self.assertEqual(report["conversation_count"], 2)
        self.assertEqual(report["last_inbound"]["locator"], "loc-1")
        self.assertEqual(report["last_outbound"]["locator"], "loc-3")
        self.assertEqual([m["direction"] for m in report["timeline"]], ["unknown"])
        self.assertTrue(report["first_contact"].startswith("2026-05-01"))
        self.assertTrue(report["last_contact"].startswith("2026-05-03"))
        window = self.brief("--date-to", "2026-05-01", person=f"Sam <{PERSON}>")
        self.assertEqual(window["message_count"], 2)
        self.assertEqual(self.brief(person="sam%+work@example.test")["message_count"], 0)
        self.assertIn("Last outbound", self.brief(text=True))
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_totals_exceed_search_page_and_operator_is_explicit(self):
        self.index(*(self.record(i, locator_account="local") for i in range(1, 206)))
        self.assertIsNone(self.brief()["last_inbound"])
        report = self.brief("--me", ME)
        self.assertEqual(report["message_count"], 205)
        self.assertEqual(len(report["timeline"]), 10)
        self.assertIsNotNone(report["last_inbound"])

    def test_unavailable_and_undated_messages_are_excluded(self):
        self.index(self.record(1), self.record(2))
        self.conn.execute("UPDATE messages SET sent_at = 'undated' WHERE locator_export_id = 'loc-1'")
        self.conn.execute("""
            INSERT INTO ingest_decisions (
                locator_export_id, thread_key, lane, thread_confidence, suppression_action,
                extraction_eligible, reason_codes, source_state
            ) VALUES ('loc-2', 'thread-a', 'project', 'high', 'allow', 1, '', 'missing')
        """)
        self.conn.commit()
        report = self.brief()
        self.assertEqual(report["message_count"], 0)
        self.assertIn("Unavailable messages were excluded.", report["coverage"])
        self.assertIn("Messages without reliable timestamps were excluded.", report["coverage"])

    def test_reviews_require_exact_evidence_and_current_correction(self):
        self.index(self.record(1), self.record(2, sender="other@example.test"))
        for name in ("good", "edit", "reject", "rollback", "pending", "other", "missing", "mixed", "stale"):
            ids = [2] if name == "other" else [1, 2] if name == "mixed" else [1]
            enqueue_candidate(self.conn, {
                "artifact_id": name, "artifact_type": "decision" if name == "good" else "thread_summary",
                "source_thread_key": "thread-a", "source_message_ids": [f"<m{i}@example.test>" for i in ids],
                "source_locators": [{"export_id": f"loc-{i}"} for i in ids],
                "evidence_refs": ["absent" if name == "missing" else "subject"],
                "summary": name, "confidence": "high", "provenance": "deterministic",
                "rule_version": "v1", "extractor_version": "v1", "model_version": None,
                "review_status": "candidate",
            })
            if name == "pending":
                continue
            decide(self.conn, name, "rejected" if name == "reject" else "approved",
                   reviewer_identity="reviewer", expected_revision=0)
            if name in {"edit", "stale"}:
                decide(self.conn, name, "corrected", corrected_summary="Current",
                       reviewer_identity="reviewer", expected_revision=1)
            if name == "rollback":
                decide(self.conn, name, "rollback_needed", reviewer_notes="Undo",
                       reviewer_identity="reviewer", expected_revision=1)
        self.conn.execute("DROP TRIGGER promotion_queue_review_snapshot_consistent")
        self.conn.execute("UPDATE promotion_queue SET corrected_summary = 'Conflict' WHERE artifact_id = 'stale'")
        self.conn.commit()
        reviewed = self.brief()["reviewed"]
        self.assertEqual({r["artifact_id"]: r["summary"] for r in reviewed}, {"good": "good", "edit": "Current"})
        self.assertEqual(self.brief("--date-from", "2026-05-02")["reviewed"], [])

    def test_invalid_options_and_missing_db_fail_without_creation(self):
        self.brief(person="example.test", rc=2)
        self.brief("--limit", "0", rc=2)
        self.brief("--date-from", "2026-05-02", "--date-to", "2026-05-01", rc=2)
        self.path = self.path.parent / "missing.db"
        self.brief(rc=2)
        self.assertFalse(self.path.exists())
