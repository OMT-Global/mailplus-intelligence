"""Synthetic review, task and worklist integration tests."""

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from mailplus_intelligence.cli import main
from mailplus_intelligence.commitments import history, list_commitments, record_action
from mailplus_intelligence.queue import decide, enqueue_candidate, get_item
from mailplus_intelligence.schema import apply_all_migrations
from mailplus_intelligence.sqlite import connect_sqlite


class CommitmentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "review.db"
        self.conn = connect_sqlite(self.path)
        self.addCleanup(self.conn.close)
        apply_all_migrations(self.conn)
        self.now = datetime.fromisoformat("2031-07-04T00:00:00Z")

    def candidate(self, key="item", kind="obligation", approved=True):
        enqueue_candidate(self.conn, dict(
            artifact_id=key, artifact_type=kind, source_thread_key="thread-1",
            source_message_ids=["<msg@example.test>"], source_locators=["ref-1"],
            evidence_refs=["ref-1"], summary="Private synthetic action",
            confidence="high", review_status="candidate", provenance="deterministic",
            extractor_version="v1", rule_version="r1", model_version=None,
        ))
        if approved:
            decide(self.conn, key, "approved", reviewer_identity="reviewer", expected_revision=0)

    def confirm(self, key="item", due=None):
        return record_action(self.conn, key, "confirm", expected_revision=0,
                             owner="me", source_revision=1, due_date=due)

    def work(self):
        return list_commitments(self.conn, as_of=self.now)

    def cli(self, *args, expected=0, text=False):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = main(["--db", str(self.path), "commitments", *args, *([] if text else ["--json"])])
        self.assertEqual(result, expected, err.getvalue())
        output = (err if expected else out).getvalue()
        self.assertNotIn("Private synthetic", output)
        return output if text else json.loads(output)

    def test_empty_read_does_not_initialize_and_invalid_review_fails_closed(self):
        self.assertEqual(self.cli("list"), [])
        self.candidate(approved=False)
        self.candidate("other", "event")
        for key in ("item", "other", "absent"):
            with self.assertRaises(ValueError):
                self.confirm(key)
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='commitment_events'"
        ).fetchone())

    def test_unmatched_review_is_refused(self):
        self.candidate()
        self.confirm()
        self.conn.execute("DROP TRIGGER promotion_queue_review_snapshot_consistent")
        self.conn.execute("UPDATE promotion_queue SET reviewer_identity = 'different'")
        self.conn.commit()
        with self.assertRaises(ValueError):
            self.confirm()
        self.assertEqual(self.work()[0]["bucket"], "reconcile")

    def test_unknown_date_boundary_timezone_and_cli(self):
        for key, due in (("past", "2031-07-03"), ("today", "2031-07-04"),
                         ("week", "2031-07-11"), ("later", "2031-07-12"), ("unknown", None)):
            self.candidate(key)
            self.confirm(key, due)
        self.assertEqual([r["bucket"] for r in self.work()],
                         ["overdue", "due_soon", "due_soon", "open", "undated"])
        rows = self.cli("list", "--as-of", "2031-07-03T19:00:00-05:00", "--bucket", "overdue")
        self.assertEqual(rows, [])
        self.assertIn("mpi queue inspect unknown", self.cli("list", "--bucket", "undated", text=True))
        self.assertFalse(self.cli("list", "--as-of", "2031-07-04", expected=2)["ok"])

    def test_replay_and_concurrent_edit_preserve_review(self):
        self.candidate()
        source = get_item(self.conn, "item")
        self.confirm()
        with contextlib.closing(connect_sqlite(self.path)) as second:
            rev = history(second, "item")[-1]["revision"]
            done = record_action(self.conn, "item", "complete", expected_revision=rev)
            with self.assertRaisesRegex(ValueError, "stale"):
                record_action(second, "item", "dismiss", expected_revision=rev)
        self.assertEqual(self.confirm(), done)
        self.assertEqual(record_action(self.conn, "item", "complete", expected_revision=2), done)
        self.assertEqual(self.work()[0]["bucket"], "completed")
        self.assertEqual(len(history(self.conn, "item")), 2)
        self.assertEqual(get_item(self.conn, "item"), source)

    def test_deferral_expires_and_dismissal_can_be_reopened(self):
        self.candidate()
        self.cli("confirm", "item", "--owner", "me", "--source-revision", "1", "--due", "2099-04-15")
        self.cli("defer", "item", "--until", "2099-04-01", "--expected-revision", "1")
        self.assertEqual(self.work()[0]["bucket"], "deferred")
        self.assertEqual(self.cli("list", "--as-of", "2099-04-01T00:00:00Z")[0]["bucket"], "open")
        self.cli("dismiss", "item", "--expected-revision", "2")
        self.assertEqual(self.work()[0]["bucket"], "dismissed")
        self.cli("reopen", "item", "--expected-revision", "3")
        self.assertEqual(self.work()[0]["bucket"], "open")
        self.assertEqual([row["action"] for row in self.cli("history", "item")],
                         ["confirm", "defer", "dismiss", "reopen"])

    def test_correction_requires_reconfirmation_and_rollback_blocks(self):
        self.candidate()
        self.confirm()
        decide(self.conn, "item", "corrected", reviewer_identity="reviewer",
               corrected_summary="Replacement", expected_revision=1)
        self.assertEqual(self.work()[0]["bucket"], "reconcile")
        with self.assertRaisesRegex(ValueError, "source changed"):
            record_action(self.conn, "item", "complete", expected_revision=1)
        self.cli("confirm", "item", "--source-revision", "2", "--owner", "me", "--expected-revision", "1")
        self.assertEqual(self.work()[0]["bucket"], "undated")
        decide(self.conn, "item", "rollback_needed", reviewer_identity="reviewer",
               reviewer_notes="withdrawn", expected_revision=2)
        self.assertEqual(self.work()[0]["bucket"], "reconcile")
        with self.assertRaises(ValueError):
            self.confirm()
        self.assertEqual([row["source_revision"] for row in history(self.conn, "item")], [1, 2])

    def test_invalid_inputs_and_failed_transaction_leave_log_intact(self):
        self.candidate()
        with self.assertRaises(ValueError):
            self.confirm(due="invalid")
        self.cli("confirm", "item", "--owner", "  ", "--source-revision", "1", expected=2)
        original = self.confirm()
        self.conn.executescript("""
            CREATE TRIGGER fail_action AFTER INSERT ON commitment_events
            BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END;
        """)
        self.cli("complete", "item", "--expected-revision", "1", expected=2)
        for query in ("UPDATE commitment_events SET owner='other'", "DELETE FROM commitment_events"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.conn.execute(query)
            self.conn.rollback()
        self.assertEqual(history(self.conn, "item"), [original])
