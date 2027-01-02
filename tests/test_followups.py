import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from mailplus_intelligence.cli import main
from mailplus_intelligence.followups import followups
from mailplus_intelligence.schema import apply_all_migrations
from mailplus_intelligence.sqlite import connect_sqlite
from mailplus_intelligence.sync import SyncBatch, run_sync_batch


NOW = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
ME, ALIAS, OTHER = "me@example.test", "alias@example.test", "someone@example.test"


def message(uid, date, sender=OTHER, to=ME, *, key="conversation", subject="Project update"):
    folder = "Sent" if sender in (ME, ALIAS) else "INBOX"
    return {
        "fixture_id": uid, "message_id": f"<{uid}@example.test>", "thread_hint": key,
        "subject": subject, "from": sender, "to": [to], "date": date,
        "mailbox": folder, "folder": folder,
        "locator": {"account": "local", "mailbox": folder, "folder": folder,
                    "uid": uid, "export_id": f"source-{uid}"},
    }


class FollowupTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(directory) / "mail.db")
        self.conn = self.enterContext(contextlib.closing(connect_sqlite(self.path)))
        apply_all_migrations(self.conn)
        self.conn.executemany(
            "INSERT INTO sync_checkpoints(source_name, cursor, last_success_at) VALUES (?, 'ok', ?)",
            [(source, NOW.isoformat()) for source in ("imap:INBOX", "imap:Sent")],
        )
        self.conn.commit()

    def ingest(self, *messages):
        self.assertTrue(run_sync_batch(self.conn, SyncBatch("fixture", "page", messages)).success)

    def report(self, **options):
        return followups(self.conn, self_addresses=[ME.upper(), ALIAS], as_of=NOW, **options)

    def test_late_parent_alias_and_subsequent_reply_use_utc_before_age_filter(self):
        reply = message("2", "2026-01-04T11:00:00+00:00", ALIAS, OTHER)
        reply["in_reply_to"] = "<1@example.test>"
        self.ingest(reply)
        self.ingest(message("1", "2026-01-04T12:00:00+02:00"))
        item, = self.report()["outgoing"]
        self.assertEqual((item["age_hours"], item["locator"]), (25, "source-2"))
        self.ingest(message("3", "2026-01-05T11:00:00Z", OTHER, ALIAS))
        self.assertEqual(self.report()["totals"], {"incoming": 0, "outgoing": 0})
        self.assertEqual(self.report(min_age_hours=1)["incoming"][0]["locator"], "source-3")

    def test_cc_only_self_auto_replies_and_group_mail_do_not_replace_direct_exchange(self):
        self.ingest(message("1", "2026-01-01T12:00:00Z", ME, OTHER))
        later = "2026-01-03T12:00:00Z"
        for item in (
            dict(message("2", later, OTHER, "notme@example.test"), cc=[ME]),
            message("3", later, ME, ALIAS),
            message("4", later, subject="Automatic reply: Project update"),
            message("5", later, subject="Receipt"),
            dict(message("6", later), to=[ME, "team@example.test"]),
        ):
            self.ingest(item)
        result = self.report()
        self.assertEqual(result["incoming"], [])
        self.assertEqual(result["outgoing"][0]["locator"], "source-1")
        self.assertIn("Ambiguous", result["outgoing"][0]["warnings"][0])

    def test_confidence_ties_duplicates_and_per_direction_limits(self):
        date = "2026-01-01T12:00:00Z"
        self.ingest(message("2", date, ME, OTHER))
        self.ingest(message("1", date))
        self.ingest(message("4", date, key="separate", subject="Project other"))
        # Keep the duplicate-copy case independent of the tied exchange.
        # Conflicting thread hints can otherwise split that exchange at ingest.
        self.ingest(dict(message("5", date, key="copy", subject="Project other"),
                         message_id="<4@example.test>"))
        self.conn.execute("UPDATE ingest_decisions SET thread_confidence='low'")
        report = self.report(limit=1)
        self.assertEqual(report["totals"], {"incoming": 2, "outgoing": 0})
        item, = report["incoming"]
        self.assertEqual(item["locator"], "source-1")
        self.assertIn("Uncertain thread link.", item["warnings"])

    def test_incomplete_or_stale_coverage_is_explicit(self):
        self.ingest(message("1", "2026-01-01T12:00:00Z"))
        self.conn.execute("UPDATE sync_checkpoints SET last_success_at='2026-01-02T00:00:00Z'")
        self.assertEqual(self.report()["coverage"], "stale")
        self.conn.execute("DELETE FROM sync_checkpoints WHERE source_name='imap:Sent'")
        self.assertEqual(self.report()["coverage"], "partial")
        self.assertEqual(self.report()["incoming"], [])
        self.assertIn("Sent", self.report()["warnings"][0])

    def test_cli_is_repeatable_read_only_and_omits_subjects_and_addresses(self):
        self.ingest(message("1", "2026-01-01T12:00:00Z"))
        args = ["--db", self.path, "followups", "--self", ME, "--self", ALIAS, "--as-of", NOW.isoformat()]
        before = list(self.conn.iterdump())
        for extra in ([], ["--json"], ["--json"]):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args + extra), 0)
            self.assertIn("source-1", out.getvalue())
            self.assertNotIn("Project update", out.getvalue())
            self.assertNotIn("@", out.getvalue())
            if extra:
                self.assertEqual(json.loads(out.getvalue()), self.report())
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_invalid_arguments_fail_without_creating_a_database(self):
        for options in ({"limit": 0}, {"limit": 201}, {"min_age_hours": -1}):
            with self.assertRaises(ValueError):
                self.report(**options)
        with self.assertRaises(ValueError):
            followups(self.conn, self_addresses=["example.test"], as_of=NOW)
        with self.assertRaises(ValueError):
            followups(self.conn, self_addresses=[ME], as_of=NOW.replace(tzinfo=None))
        missing = self.path + ".missing"
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["followups", "--db", missing, "--self", ME]), 2)
        self.assertFalse(Path(missing).exists())
