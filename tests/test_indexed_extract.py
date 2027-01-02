"""Local operator workflow from indexed eligibility to immutable review."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from mailplus_intelligence.cli import main
from mailplus_intelligence.queue import decide, get_item, get_queue, get_review_history
from mailplus_intelligence.schema import apply_all_migrations
from mailplus_intelligence.sqlite import connect_sqlite
from mailplus_intelligence.sync import SyncBatch, run_sync_batch


def message(uid, subject, labels=()):
    return {
        "fixture_id": str(uid), "message_id": f"<m{uid}@example.test>",
        "thread_hint": "sample-thread", "subject": subject,
        "from": f"sender{uid}@example.test", "labels": list(labels),
        "date": "2026-07-12T15:00:00Z", "mailbox": "main", "folder": "Inbox",
        "locator": {
            "uid": str(uid), "export_id": f"ref-{uid}", "account": "sample",
            "mailbox": "main", "folder": "Inbox",
        },
    }


class IndexedExtractTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "local #1.db"
        self.conn = connect_sqlite(self.path)
        self.addCleanup(self.conn.close)
        apply_all_migrations(self.conn)

    def sync(self, *messages):
        result = run_sync_batch(self.conn, SyncBatch("sample", "v1", messages))
        self.assertTrue(result.success, result)

    def extract(self, *options, thread="sample-thread", database=None, expected=0, text=False):
        args = ["extract", "--db", str(database or self.path), "--thread", thread, *options]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(args if text else [*args, "--json"])
        self.assertEqual(code, expected, err.getvalue())
        self.assertEqual((out if expected else err).getvalue(), "")
        value = (err if expected else out).getvalue()
        return value if text else json.loads(value)

    def test_mixed_eligibility_uses_saved_decisions_in_either_order(self):
        messages = [
            message(1, "Receipt for hidden invoice"),
            message(2, "Newsletter: Please review", ["project"]),
            message(3, "Important invoice", ["needs-review"]),
            message(4, "Invoice for July"),
            message(5, "Unknown topic"),
        ]
        for order in (messages, reversed(messages)):
            self.sync(*order)
            preview = self.extract()
            self.assertTrue(preview["preview"])
            summary, obligation, event = preview["candidates"]
            self.assertIn("PROJECT", summary["summary"])
            self.assertEqual(summary["source_message_ids"], ["<m2@example.test>", "<m4@example.test>"])
            self.assertEqual(summary["source_locators"], ["ref-2", "ref-4"])
            self.assertEqual(obligation["evidence_refs"], ["ref-2"])
            self.assertEqual(event["evidence_refs"], ["ref-4"])
            self.assertIn("Financial event", event["summary"])
            for item in preview["candidates"]:
                self.assertEqual(item["evidence_refs"], item["source_locators"])
                self.assertEqual(item["source_thread_key"], "sample-thread")
                self.assertIn(item["review_status"], {"candidate", "review_needed"})
            for excluded in ("hidden", "Important", "Unknown", "sender1", "sender3", "sender5"):
                self.assertNotIn(excluded, json.dumps(preview))
        report = self.extract(text=True)
        self.assertIn("Preview only", report)
        self.assertIn("ref-2, ref-4", report)
        self.assertEqual(get_queue(self.conn), [])

    def test_missing_stale_and_mismatched_decisions_fail_closed(self):
        self.sync(*(message(i, f"Project {i}") for i in range(1, 7)))
        self.conn.executescript("""
            DELETE FROM ingest_decisions WHERE locator_export_id = 'ref-1';
            UPDATE ingest_decisions SET source_state = 'missing' WHERE locator_export_id = 'ref-2';
            UPDATE ingest_decisions SET source_state = 'deleted' WHERE locator_export_id = 'ref-3';
            UPDATE ingest_decisions SET thread_key = 'other' WHERE locator_export_id = 'ref-4';
            UPDATE ingest_decisions SET suppression_action = 'suppress' WHERE locator_export_id = 'ref-5';
            UPDATE ingest_decisions SET extraction_eligible = 0 WHERE locator_export_id = 'ref-6';
        """)
        self.assertEqual(self.extract("--enqueue")["candidates"], [])
        self.assertIn("No eligible", self.extract(text=True))
        self.assertEqual(get_queue(self.conn), [])

    def test_unknown_thread_empty_thread_and_missing_database(self):
        self.assertIn("thread not found", self.extract(thread="absent", expected=2)["error"])
        self.conn.execute("INSERT INTO threads(thread_key, subject_normalized, confidence) VALUES ('empty', '', 'low')")
        self.conn.commit()
        self.assertEqual(self.extract(thread="empty")["candidates"], [])
        missing = self.path.with_name("missing.db")
        self.assertIn("--db", self.extract(database=missing, expected=2)["error"])
        self.assertFalse(missing.exists())

    def test_abbreviated_enqueue_flag_cannot_write(self):
        self.sync(message(1, "Project kickoff"))
        self.assertFalse(self.extract("--enq", expected=2)["ok"])
        self.assertEqual(get_queue(self.conn), [])

    def test_preview_and_enqueue_minimize_sensitive_metadata(self):
        self.sync(message(1, "Project update https://example.test/view?token=sensitive-value"))
        result = self.extract("--enqueue")
        self.assertNotIn("sensitive-value", json.dumps(result))
        self.assertNotIn("sensitive-value", get_queue(self.conn)[0].summary)

    def test_replay_preserves_prior_decision_and_immutable_data(self):
        self.sync(message(1, "Invoice due by Friday"))
        original = self.extract("--enqueue")
        self.assertEqual(original["queued"], 3)
        candidate = get_queue(self.conn)[0]
        event = decide(self.conn, candidate.artifact_id, "rejected",
                       reviewer_identity="operator", expected_revision=0)
        reviewed = get_item(self.conn, candidate.artifact_id)
        replay = self.extract("--enqueue")
        self.assertEqual((replay["queued"], replay["unchanged"]), (0, 3))
        self.assertEqual(replay["candidates"], original["candidates"])
        self.assertEqual(get_item(self.conn, candidate.artifact_id), reviewed)
        self.assertEqual(get_review_history(self.conn, candidate.artifact_id), [event])
        self.assertEqual(len(get_queue(self.conn)), 3)

    def test_changed_evidence_conflicts_without_leaking_or_replacing_data(self):
        self.sync(message(1, "Project kickoff"))
        self.extract("--enqueue")
        original = get_queue(self.conn)
        # Keep the same subject, sender, locator and count. Only the source
        # message ID behind this summary has changed.
        changed = message(1, "Project kickoff")
        changed["message_id"] = "<private-change@example.test>"
        self.sync(changed)
        error = self.extract("--enqueue", expected=2)["error"]
        self.assertIn("conflict", error)
        self.assertNotIn("private-change", error)
        self.assertEqual(get_queue(self.conn), original)

    def test_later_insert_failure_rolls_back_the_whole_set(self):
        self.sync(message(1, "Invoice due by Friday"))
        self.conn.executescript("""
            CREATE TRIGGER reject_event BEFORE INSERT ON promotion_queue
            WHEN NEW.artifact_type = 'event'
            BEGIN SELECT RAISE(ABORT, 'private details'); END;
        """)
        error = self.extract("--enqueue", expected=2)["error"]
        self.assertNotIn("private details", error)
        self.assertEqual(get_queue(self.conn), [])
        self.conn.execute("DROP TRIGGER reject_event")
        self.assertIn("Queued 3", self.extract("--enqueue", text=True))

    def test_large_threads_never_silently_truncate_references(self):
        self.sync(*(message(i, "Project update") for i in range(101)))
        self.assertIn("too many", self.extract("--enqueue", expected=2)["error"])
        self.assertEqual(get_queue(self.conn), [])
