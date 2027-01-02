"""Local briefing across day boundaries, incomplete coverage and optional worklists."""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mailplus_intelligence.brief import daily_brief, format_brief
from mailplus_intelligence.cli import main
from mailplus_intelligence.fixtures import load_metadata_fixture_corpus
from mailplus_intelligence.queue import decide, enqueue_candidate
from mailplus_intelligence.schema import apply_all_migrations
from mailplus_intelligence.sqlite import connect_sqlite
from mailplus_intelligence.sync import SyncBatch, run_sync_batch


NOW = datetime.fromisoformat("2026-03-09T12:00:00Z")


class DailyBriefTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(folder) / "mail #1.db"
        self.conn = self.enterContext(contextlib.closing(connect_sqlite(self.db)))
        apply_all_migrations(self.conn)

    def report(self, **kwargs):
        return daily_brief(self.db, "2026-03-08", "America/Chicago", now=NOW, **kwargs)

    def test_daylight_saving_windows_are_local_calendar_days(self):
        activity = self.report()["activity"]
        self.assertEqual(activity["start"], "2026-03-08T00:00:00-06:00")
        self.assertEqual(activity["end_exclusive"], "2026-03-09T00:00:00-05:00")
        autumn = daily_brief(self.db, "2026-11-01", "America/Chicago")["activity"]
        self.assertEqual(autumn["start"], "2026-11-01T00:00:00-05:00")
        self.assertEqual(autumn["end_exclusive"], "2026-11-02T00:00:00-06:00")

    def test_arrivals_exclude_suppressed_replayed_and_duplicated_messages(self):
        messages = load_metadata_fixture_corpus("fixtures/mailplus_metadata").messages[:6]
        batch = SyncBatch("fixture", "v1", messages)
        self.assertTrue(run_sync_batch(self.conn, batch).success)
        stamps = ["2026-03-08 06:00:00", "2026-03-09T04:59:59.999999Z",
                  "2026-03-09T05:00:00Z", "2026-03-08T08:00:00Z",
                  "2026-03-08T09:00:00Z", "2026-03-08T10:00:00Z"]
        with self.conn:
            self.conn.executemany("UPDATE messages SET created_at = ? WHERE id = ?",
                                  [(stamp, i) for i, stamp in enumerate(stamps, start=1)])
        self.assertTrue(run_sync_batch(self.conn, batch).success)
        with self.conn:
            self.conn.execute("UPDATE messages SET message_id = (SELECT message_id FROM messages WHERE id=1) WHERE id=4")
            self.conn.execute("UPDATE ingest_decisions SET lane='project', suppression_action='allow', thread_key='alpha'")
            self.conn.execute("UPDATE ingest_decisions SET thread_key='beta' WHERE locator_export_id=(SELECT locator_export_id FROM messages WHERE id=5)")
            self.conn.execute("UPDATE ingest_decisions SET suppression_action='suppress' WHERE locator_export_id=(SELECT locator_export_id FROM messages WHERE id=6)")
        before = list(self.conn.iterdump())
        first = self.report(limit=1)
        self.assertEqual(first["activity"]["arrivals"], {
            "total": 3, "late": 3, "by_lane": {"project": 3},
            "groups": [{"thread": "alpha", "lane": "project", "count": 2, "late": 2}],
        })
        self.assertEqual(first, self.report(limit=1))
        self.assertNotIn("example.test", json.dumps(first))
        self.assertEqual(before, list(self.conn.iterdump()))

    def test_review_activity_is_separate_from_current_backlog(self):
        candidate = {
            "artifact_type": "obligation", "source_thread_key": "alpha",
            "source_message_ids": ["<one@example.test>"], "source_locators": ["ref-1"],
            "evidence_refs": ["ref-1"], "summary": "Private content",
            "confidence": "high", "review_status": "candidate", "provenance": "deterministic",
            "extractor_version": "test", "model_version": None, "rule_version": "rules",
            "created_at": "2026-01-01T00:00:00Z",
        }
        with patch("mailplus_intelligence.queue._utc_now", return_value="2026-03-08T12:00:00Z"):
            item = enqueue_candidate(self.conn, candidate)
            for i, status in enumerate(("deferred", "approved")):
                decide(self.conn, item, status, expected_revision=i, reviewer_identity="private@example.test")
        with patch("mailplus_intelligence.queue._utc_now", return_value="2026-01-01T00:00:00Z"):
            enqueue_candidate(self.conn, candidate)
        report = self.report()
        self.assertEqual(report["activity"]["candidates"], 1)
        self.assertEqual(report["activity"]["review_events"], 2)
        self.assertEqual(report["activity"]["by_decision"], {"approved": 1, "deferred": 1})
        self.assertEqual(report["current"]["pending_reviews"], 1)
        self.assertNotIn("Private", json.dumps(report))

    def test_empty_day_and_source_freshness(self):
        self.assertEqual(self.report()["coverage"]["status"], "missing")
        self.assertEqual(self.report()["activity"]["arrivals"]["total"], 0)
        with self.conn:
            self.conn.execute("INSERT INTO sync_checkpoints(source_name,cursor,last_success_at) VALUES ('imap:INBOX','v1','2026-03-09T04:00:00Z')")
        self.assertEqual(self.report()["coverage"]["status"], "partial")
        with self.conn:
            self.conn.execute("INSERT INTO sync_checkpoints(source_name,cursor,last_success_at) VALUES ('imap:Sent Items','v2','2026-03-01T00:00:00Z')")
        self.assertIn("Source coverage: stale", format_brief(self.report()))
        with self.conn:
            self.conn.execute("UPDATE sync_checkpoints SET last_success_at='2026-03-09T04:00:00Z'")
        self.assertFalse(self.report()["coverage"]["incomplete"])

    def test_optional_providers_filter_completed_items_and_private_data(self):
        followups = Mock(return_value={"coverage": "partial", "totals": {"incoming": 1, "outgoing": 2}})
        commitments = Mock(return_value=[
            dict(bucket="overdue", artifact_id="one", due_date="2026-03-04", owner="private"),
            dict(bucket="completed"), dict(bucket="reconcile"), dict(bucket="undated"),
        ])
        with patch.dict(sys.modules, {
            "mailplus_intelligence.followups": SimpleNamespace(followups=followups),
            "mailplus_intelligence.commitments": SimpleNamespace(list_commitments=commitments),
        }):
            report = self.report(addresses=["mine@example.test"])
        self.assertEqual(report["current"]["confirmed"], {
            "total": 2, "due": 1, "items": [{"id": "one", "due": "2026-03-04"}],
        })
        self.assertEqual(report["current"]["suggested"]["totals"]["outgoing"], 2)
        self.assertEqual(commitments.call_args.kwargs["as_of"].isoformat(), "2026-03-09T07:00:00-05:00")
        self.assertNotIn("private", json.dumps(report))
        self.assertIn("mpi queue inspect one", format_brief(report))
        with patch.dict(sys.modules, {"mailplus_intelligence.commitments": None,
                                      "mailplus_intelligence.followups": None}):
            missing = self.report(addresses=["mine@example.test"])
        self.assertIsNone(missing["current"]["confirmed"])
        self.assertIsNone(missing["current"]["suggested"])

    def test_cli_json_text_and_errors(self):
        args = ["brief", "--db", str(self.db), "--date", "2026-03-08", "--timezone", "UTC"]
        for extra in ([], ["--json"]):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(args + extra), 0)
            self.assertIn("missing", output.getvalue())
        missing = self.db.with_name("absent.db")
        for invalid in (["--db", str(missing)], ["--limit", "0"], ["--timezone", "No/Zone"], ["--date", "oops"]):
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(main(args + invalid + ["--json"]), 2)
            self.assertFalse(json.loads(errors.getvalue())["ok"])
        self.assertFalse(missing.exists())
