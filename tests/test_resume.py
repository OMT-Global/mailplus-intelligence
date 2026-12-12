"""Offline restart, ownership and checkpoint race coverage for issue #213."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from mailplus_intelligence.cli import main
from mailplus_intelligence.live_adapter import LiveAdapterConfig, fetch_batch
from mailplus_intelligence.resume import apply_page, read_binding
from mailplus_intelligence.schema import apply_all_migrations
from mailplus_intelligence.sqlite import connect_sqlite
from mailplus_intelligence.sync import get_checkpoint
from test_live_adapter import RangeSearchIMAP


class ResumeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "index.db"
        self.config = LiveAdapterConfig("private.example.test", "private-user", "private-value", page_size=2)
        self.conn = connect_sqlite(self.path)
        self.addCleanup(self.conn.close)
        apply_all_migrations(self.conn)

    def run_cli(self, clients, *args, config=None, rc=0, path=None):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch("mailplus_intelligence.live_adapter.load_live_config", return_value=config or self.config),
            patch("imaplib.IMAP4_SSL", side_effect=clients) as factory,
            redirect_stdout(out), redirect_stderr(err),
        ):
            status = main(["sync", "run", "--db", str(path or self.path), "--json", *args])
        self.assertEqual(status, rc, err.getvalue())
        self.assertEqual(factory.call_count, len(clients))
        self.assertNotIn("private", out.getvalue() + err.getvalue())
        return json.loads(out.getvalue() or err.getvalue())

    def test_resume_missing_or_conflicting_never_connects(self):
        missing = self.path.with_name("missing.db")
        self.assertIn("without --resume", self.run_cli([], "--resume", path=missing, rc=2)["error"])
        self.assertFalse(missing.exists())
        self.assertIn("without --resume", self.run_cli([], "--resume", rc=2)["error"])
        self.assertFalse(self.run_cli([], "--resume", "--cursor", "uidvalidity:42;uid:1", rc=2)["ok"])

    def test_partial_restart_with_rotated_credentials_and_dry_run(self):
        self.run_cli([RangeSearchIMAP([1, 2]), RangeSearchIMAP([3], fail_uid=3)], "--max-pages", "2", rc=1)
        before = read_binding(self.conn, self.config)
        self.assertEqual(before.cursor, "uidvalidity:42;uid:2")
        preview = self.run_cli([RangeSearchIMAP([1, 2, 3])], "--resume", "--dry-run")
        self.assertEqual(preview["inserted"], 1)
        self.assertEqual(before, read_binding(self.conn, self.config))
        result = self.run_cli([RangeSearchIMAP([1, 2, 3])], "--resume",
                              config=replace(self.config, token="rotated-private"))
        self.assertEqual((result["inserted"], result["unchanged"]), (1, 0))
        self.assertEqual(result["committed_cursor"], "uidvalidity:42;uid:3")

    def test_account_endpoint_and_generation_mismatch_even_on_replay(self):
        self.run_cli([RangeSearchIMAP([1])])
        before = list(self.conn.iterdump())
        for args in ((), ("--resume",), ("--cursor", "uidvalidity:42;uid:0")):
            for change in (dict(host="private-alt"), dict(port=1993), dict(user="private-alt")):
                with self.subTest(args=args, change=next(iter(change))):
                    error = self.run_cli([], *args, config=replace(self.config, **change), rc=2)
                    self.assertIn("mismatch", error["error"])
            self.run_cli([RangeSearchIMAP([1], uidvalidity=b"43")], *args, rc=2)
        self.assertEqual(before, list(self.conn.iterdump()))

    def test_mailboxes_have_independent_progress_and_equal_uids(self):
        self.run_cli([RangeSearchIMAP([1, 2])])
        sent = replace(self.config, mailbox="private-sent")
        self.run_cli([], "--resume", config=sent, rc=2)
        result = self.run_cli([RangeSearchIMAP([1])], config=sent)
        self.assertEqual(result["inserted"], 1)
        self.assertEqual(read_binding(self.conn, self.config).cursor, "uidvalidity:42;uid:2")
        self.assertEqual(read_binding(self.conn, sent).cursor, "uidvalidity:42;uid:1")

    def test_manual_replay_does_not_rewind(self):
        self.run_cli([RangeSearchIMAP([5, 6])])
        result = self.run_cli([RangeSearchIMAP([1, 2, 5, 6])], "--cursor", "uidvalidity:42;uid:0")
        self.assertEqual(result["cursor"], "uidvalidity:42;uid:2")
        self.assertEqual(result["committed_cursor"], "uidvalidity:42;uid:6")
        self.assertEqual(get_checkpoint(self.conn, "imap:INBOX")["cursor"], result["committed_cursor"])

    def test_legacy_history_kept_and_new_index_retry(self):
        self.conn.execute("INSERT INTO sync_checkpoints(source_name,cursor) VALUES('imap:INBOX','uidvalidity:42;uid:1')")
        self.conn.commit()
        before = list(self.conn.iterdump())
        for args in ((), ("--resume",)):
            self.assertIn("reindex", self.run_cli([], *args, rc=2)["error"])
        self.run_cli([RangeSearchIMAP([1])], path=self.path.with_name("new.db"))
        self.assertEqual(before, list(self.conn.iterdump()))

    def test_older_index_is_not_migrated_by_sync(self):
        self.conn.execute("PRAGMA user_version = 5")
        self.conn.execute("DROP TABLE message_locator_history")
        before = list(self.conn.iterdump())
        for args in ((), ("--resume",)):
            self.assertIn("reindex", self.run_cli([], *args, rc=2)["error"])
        self.assertEqual(before, list(self.conn.iterdump()))
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 5)

    def test_concurrent_progress_rejected_before_writes(self):
        self.run_cli([RangeSearchIMAP([1])])
        stale = read_binding(self.conn, self.config)
        later = fetch_batch(self.config, stale.cursor, client_factory=lambda *_: RangeSearchIMAP([3]))
        self.run_cli([RangeSearchIMAP([2])], "--resume")
        with self.assertRaisesRegex(ValueError, "concurrently"):
            apply_page(self.conn, self.config, stale, later, dry_run=False)
        self.assertEqual(read_binding(self.conn, self.config).cursor, "uidvalidity:42;uid:2")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 2)

    def test_binding_failure_rolls_back_checkpoint_and_messages(self):
        self.run_cli([RangeSearchIMAP([1])])
        self.conn.executescript("""
            CREATE TRIGGER fail_binding BEFORE UPDATE ON imap_binding
            BEGIN SELECT RAISE(FAIL, 'private error'); END;
        """)
        before = list(self.conn.iterdump())
        self.run_cli([RangeSearchIMAP([2])], "--resume", rc=1)
        self.assertEqual(before, list(self.conn.iterdump()))
