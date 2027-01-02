"""Tests for live_adapter.py gate and stub behaviour."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mailplus_intelligence.cli import main
from mailplus_intelligence.live_adapter import (
    LiveAuthenticationError,
    LiveBackendUnavailable,
    LiveCursorInvalidated,
    LiveAdapterNotConfigured,
    LiveAdapterConfig,
    fetch_batch,
    load_live_config,
)
from mailplus_intelligence.schema import apply_all_migrations
from mailplus_intelligence.sqlite import connect_sqlite
from mailplus_intelligence.sync import get_checkpoint, run_sync_batch


class LiveAdapterConfigTests(unittest.TestCase):
    @mock.patch.dict(os.environ, {}, clear=True)
    def test_raises_when_env_absent(self) -> None:
        with self.assertRaisesRegex(
            LiveAdapterNotConfigured,
            "Export these process environment variables before retrying",
        ):
            load_live_config()

    @mock.patch.dict(
        os.environ,
        {
            "MAILPLUS_HOST": "private-host.example.invalid",
            "MAILPLUS_USER": "private-user@example.invalid",
        },
        clear=True,
    )
    def test_missing_variable_error_does_not_echo_configured_values(self) -> None:
        with self.assertRaises(LiveAdapterNotConfigured) as raised:
            load_live_config()

        message = str(raised.exception)
        self.assertIn("MAILPLUS_TOKEN", message)
        self.assertNotIn("private-host.example.invalid", message)
        self.assertNotIn("private-user@example.invalid", message)

    @mock.patch.dict(
        os.environ,
        {
            "MAILPLUS_HOST": "imap.example.com",
            "MAILPLUS_USER": "user@example.com",
            "MAILPLUS_TOKEN": "synthetic-token",
        },
        clear=True,
    )
    def test_loads_config_from_env(self) -> None:
        config = load_live_config()
        self.assertEqual(config.host, "imap.example.com")
        self.assertEqual(config.user, "user@example.com")
        self.assertEqual(config.token, "synthetic-token")
        self.assertEqual(config.mailbox, "INBOX")
        self.assertEqual(config.page_size, 50)

    @mock.patch.dict(
        os.environ,
        {
            "MAILPLUS_HOST": "imap.example.com",
            "MAILPLUS_USER": "user@example.com",
            "MAILPLUS_TOKEN": "synthetic-token",
            "MAILPLUS_MAILBOX": "Sent",
            "MAILPLUS_PAGE_SIZE": "25",
        },
        clear=True,
    )
    def test_optional_env_overrides(self) -> None:
        config = load_live_config()
        self.assertEqual(config.mailbox, "Sent")
        self.assertEqual(config.page_size, 25)

    @mock.patch.dict(
        os.environ,
        {
            "MAILPLUS_HOST": "imap.example.com",
            "MAILPLUS_USER": "user@example.com",
            "MAILPLUS_TOKEN": "synthetic-token",
            "MAILPLUS_PAGE_SIZE": "unbounded",
        },
        clear=True,
    )
    def test_invalid_page_size_has_an_actionable_redacted_error(self) -> None:
        with self.assertRaisesRegex(
            LiveAdapterNotConfigured,
            "MAILPLUS_PAGE_SIZE must be an integer from 1 through 1000",
        ) as raised:
            load_live_config()
        self.assertNotIn("synthetic-token", str(raised.exception))

    @mock.patch.dict(
        os.environ,
        {
            "MAILPLUS_HOST": " imap.example.com ",
            "MAILPLUS_USER": " user@example.com ",
            "MAILPLUS_TOKEN": " synthetic-token ",
            "MAILPLUS_MAILBOX": "   ",
        },
        clear=True,
    )
    def test_empty_mailbox_is_rejected_without_echoing_credentials(self) -> None:
        with self.assertRaisesRegex(
            LiveAdapterNotConfigured,
            "MAILPLUS_MAILBOX must contain",
        ) as raised:
            load_live_config()
        self.assertNotIn("synthetic-token", str(raised.exception))


class FakeIMAP:
    def __init__(self, *, uidvalidity: bytes = b"42", login_status: str = "OK") -> None:
        self.uidvalidity = uidvalidity
        self.login_status = login_status
        self.fetch_arguments: list[tuple] = []

    def login(self, user, password):
        return self.login_status, [b"ok"]

    def select(self, mailbox, readonly=False):
        self.readonly = readonly
        return "OK", [b"2"]

    def response(self, code):
        return "OK", [self.uidvalidity]

    def uid(self, command, *args):
        if command == "search":
            return "OK", [b"10 11"]
        self.fetch_arguments.append((command, *args))
        uid = args[0]
        headers = (
            f"Message-ID: <imap-{uid}@example.test>\r\n"
            "Subject: Read-only metadata\r\n"
            "From: sender@example.test\r\n"
            "To: recipient@example.test\r\n"
            "Date: Mon, 05 Jan 2026 14:00:00 +0000\r\n\r\n"
        ).encode()
        return "OK", [(b"11 (FLAGS (\\Seen \\Flagged))", headers)]

    def logout(self):
        return "BYE", [b"done"]


class LiveAdapterIMAPTests(unittest.TestCase):
    def _make_config(self):
        return LiveAdapterConfig(host="imap.example.com", user="u@example.com", token="t")

    def test_fetches_headers_only_and_builds_uidvalidity_cursor(self) -> None:
        fake = FakeIMAP()
        batch = fetch_batch(self._make_config(), client_factory=lambda *_: fake)
        self.assertTrue(fake.readonly)
        self.assertEqual(batch.cursor, "uidvalidity:42;uid:11")
        self.assertEqual(len(batch.messages), 2)
        self.assertEqual(batch.messages[0]["flags"], ["\\Seen", "\\Flagged"])
        self.assertTrue(all("BODY.PEEK[HEADER.FIELDS" in call[2] for call in fake.fetch_arguments))
        self.assertFalse(any("RFC822" in call[2] for call in fake.fetch_arguments))

    def test_empty_search_preserves_checkpoint_and_logs_out(self) -> None:
        for response in ([None], [b""], []):
            for cursor, expected_uid in (("", 0), ("uidvalidity:42;uid:11", 11)):
                with self.subTest(response=response, cursor=cursor):
                    fake = FakeIMAP()
                    with mock.patch.object(fake, "uid", return_value=("OK", response)) as uid_call:
                        with mock.patch.object(fake, "logout", wraps=fake.logout) as logout:
                            batch = fetch_batch(self._make_config(), cursor, client_factory=lambda *_: fake)
                    self.assertEqual(batch.messages, ())
                    self.assertEqual(batch.cursor, f"uidvalidity:42;uid:{expected_uid}")
                    self.assertEqual(uid_call.call_count, 1)
                    self.assertEqual(uid_call.call_args.args[0], "search")
                    logout.assert_called_once_with()

    def test_uidvalidity_change_fails_closed(self) -> None:
        with self.assertRaises(LiveCursorInvalidated):
            fetch_batch(self._make_config(), "uidvalidity:old;uid:10", client_factory=lambda *_: FakeIMAP())

    def test_authentication_failure_is_typed(self) -> None:
        with self.assertRaises(LiveAuthenticationError):
            fetch_batch(self._make_config(), client_factory=lambda *_: FakeIMAP(login_status="NO"))


class RangeSearchIMAP(FakeIMAP):
    """Model RFC 3501 UID ranges, including reversed ranges at mailbox EOF."""

    def __init__(self, uids, *, fail_uid=None, **kwargs):
        super().__init__(**kwargs)
        self.uids = uids
        self.fail_uid = fail_uid
        self.logged_out = False

    def uid(self, command, *args):
        if command == "search":
            if not self.uids:
                return "OK", [b""]
            start = int(args[1].removeprefix("UID ").split(":")[0])
            lower, upper = sorted((start, max(self.uids)))
            matches = [uid for uid in self.uids if lower <= uid <= upper]
            return "OK", [" ".join(map(str, matches)).encode()]
        if int(args[0]) == self.fail_uid:
            raise OSError("synthetic connection loss")
        return super().uid(command, *args)

    def logout(self):
        self.logged_out = True
        return super().logout()


class LiveAdapterRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = LiveAdapterConfig(
            host="imap.example.test", user="user@example.test", token="synthetic"
        )
        self.conn = connect_sqlite(":memory:")
        apply_all_migrations(self.conn)
        self.addCleanup(self.conn.close)

    def sync(self, fake, cursor="", *, config=None):
        batch = fetch_batch(config or self.config, cursor, client_factory=lambda *_: fake)
        result = run_sync_batch(self.conn, batch)
        self.assertTrue(result.success, result.write_errors)
        return batch, result

    def test_caught_up_poll_does_not_reingest_last_message(self) -> None:
        initial, _ = self.sync(RangeSearchIMAP([10, 11]))
        fake = RangeSearchIMAP([10, 11])

        batch, result = self.sync(fake, initial.cursor)

        self.assertEqual(batch.messages, ())
        self.assertEqual(batch.cursor, initial.cursor)
        self.assertEqual(result.accounted, 0)
        self.assertEqual(fake.fetch_arguments, [])
        self.assertTrue(fake.logged_out)

    def test_expunged_tail_does_not_move_checkpoint_backwards(self) -> None:
        initial, _ = self.sync(RangeSearchIMAP([10, 11]))
        fake = RangeSearchIMAP([10])

        batch, _ = self.sync(fake, initial.cursor)

        self.assertEqual(batch.cursor, initial.cursor)
        self.assertEqual(batch.messages, ())
        self.assertEqual(get_checkpoint(self.conn, batch.source_name)["cursor"], initial.cursor)
        self.assertEqual(fake.fetch_arguments, [])

    def test_numeric_pagination_does_not_skip_uids_in_search_response(self) -> None:
        config = LiveAdapterConfig(
            host=self.config.host, user=self.config.user, token=self.config.token, page_size=2
        )
        cursor = ""
        ingested = []
        for _ in range(3):
            batch, _ = self.sync(RangeSearchIMAP([10, 100, 9]), cursor, config=config)
            ingested.extend(message["locator"]["uid"] for message in batch.messages)
            cursor = batch.cursor

        self.assertEqual(ingested, ["9", "10", "100"])
        self.assertEqual(cursor, "uidvalidity:42;uid:100")

    def test_empty_mailbox_preserves_checkpoint(self) -> None:
        initial, _ = self.sync(RangeSearchIMAP([10]))
        batch, result = self.sync(RangeSearchIMAP([]), initial.cursor)
        self.assertEqual(batch.cursor, initial.cursor)
        self.assertEqual(result.accounted, 0)

    def test_partial_fetch_disconnect_keeps_checkpoint_and_retry_recovers(self) -> None:
        initial, _ = self.sync(RangeSearchIMAP([9]))
        fake = RangeSearchIMAP([9, 10, 11], fail_uid=11)
        with self.assertRaises(LiveBackendUnavailable):
            self.sync(fake, initial.cursor)
        self.assertEqual(len(fake.fetch_arguments), 1)
        self.assertTrue(fake.logged_out)
        self.assertEqual(get_checkpoint(self.conn, initial.source_name)["cursor"], initial.cursor)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)

        batch, result = self.sync(RangeSearchIMAP([9, 10, 11]), initial.cursor)
        self.assertEqual(result.inserted, 2)
        self.assertEqual(batch.cursor, "uidvalidity:42;uid:11")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 3)
        _, replayed = self.sync(RangeSearchIMAP([9, 10, 11]), initial.cursor)
        self.assertEqual(replayed.inserted, 0)
        self.assertEqual(replayed.unchanged, 2)

    def test_uidvalidity_change_preserves_committed_data_and_checkpoint(self) -> None:
        initial, _ = self.sync(RangeSearchIMAP([10]))
        fake = RangeSearchIMAP([10], uidvalidity=b"43")
        with self.assertRaises(LiveCursorInvalidated):
            self.sync(fake, initial.cursor)
        self.assertTrue(fake.logged_out)
        self.assertEqual(fake.fetch_arguments, [])
        self.assertEqual(get_checkpoint(self.conn, initial.source_name)["cursor"], initial.cursor)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)


class BoundedSyncCLITests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / "sync.db")
        self.conn = connect_sqlite(self.path)
        self.addCleanup(self.conn.close)
        apply_all_migrations(self.conn)
        self.config = LiveAdapterConfig("imap.example.test", "user@example.test", "synthetic", page_size=2)

    def sync(self, clients, *args, rc=0, as_json=True):
        stdout = io.StringIO()
        stderr = io.StringIO()
        argv = ["sync", "run", "--db", self.path, *args]
        if as_json:
            argv.append("--json")
        with (
            mock.patch("mailplus_intelligence.live_adapter.load_live_config", return_value=self.config),
            mock.patch("imaplib.IMAP4_SSL", side_effect=clients) as factory,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(main(argv), rc, stderr.getvalue())
        self.assertEqual(factory.call_count, len(clients))
        self.assertTrue(all(c.logged_out and c.readonly for c in clients))
        self.assertNotIn("synthetic", stdout.getvalue() + stderr.getvalue())
        return json.loads(stdout.getvalue() or stderr.getvalue()) if as_json else stdout.getvalue()

    def assert_checkpoint(self, uid, count):
        self.assertEqual(get_checkpoint(self.conn, "imap:INBOX")["cursor"], f"uidvalidity:42;uid:{uid}")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], count)

    def test_default_one_page_and_explicit_resume_until_short_page(self):
        uids = [3, 4, 6, 9, 13]
        initial = self.sync([RangeSearchIMAP(uids)])
        self.assertEqual(initial["stop_reason"], "page_limit")
        self.assert_checkpoint(4, 2)
        clients = [RangeSearchIMAP(uids), RangeSearchIMAP(uids)]
        payload = self.sync(clients, "--cursor", initial["cursor"], "--max-pages", "10")
        self.assertEqual(payload["pages"], 2)
        self.assertEqual(payload["inserted"], 3)
        self.assertEqual(payload["stop_reason"], "exhausted")
        self.assertEqual(payload["committed_cursor"], "uidvalidity:42;uid:13")
        self.assertTrue(all("BODY.PEEK[HEADER.FIELDS" in args[2] for c in clients for args in c.fetch_arguments))
        self.assert_checkpoint(13, 5)

    def test_page_budget_replay_and_empty_tail(self):
        uids = [1, 2, 3, 4]
        text = self.sync([RangeSearchIMAP(uids) for _ in range(2)], "--max-pages", "2", as_json=False)
        for field in ("pages=2", "inserted=4", "stop_reason=page_limit", "committed_cursor=uidvalidity:42;uid:4"):
            self.assertIn(field, text)
        replay = self.sync([RangeSearchIMAP(uids) for _ in range(3)], "--max-pages", "4")
        self.assertEqual(replay["unchanged"], 4)
        self.assertEqual(replay["stop_reason"], "exhausted")
        self.assert_checkpoint(4, 4)

    def test_dry_run_advances_only_in_memory(self):
        initial = self.sync([RangeSearchIMAP([1])])
        checkpoint = get_checkpoint(self.conn, "imap:INBOX")
        payload = self.sync([RangeSearchIMAP([2, 3, 4]) for _ in range(2)],
                            "--cursor", initial["cursor"], "--dry-run", "--max-pages", "2")
        self.assertEqual(payload["inserted"], 3)
        self.assertEqual(payload["fetched_cursor"], "uidvalidity:42;uid:4")
        self.assertIsNone(payload["committed_cursor"])
        self.assertEqual(get_checkpoint(self.conn, "imap:INBOX"), checkpoint)
        self.assert_checkpoint(1, 1)

    def test_dry_run_without_database_does_not_create_one(self):
        self.path += ".preview"
        payload = self.sync([RangeSearchIMAP([1])], "--dry-run", "--max-pages", "2")
        self.assertEqual(payload["inserted"], 1)
        self.assertFalse(Path(self.path).exists())

    def test_malformed_server_reply_is_not_echoed(self):
        fake = RangeSearchIMAP([3])
        with mock.patch.object(fake, "uid", return_value=("OK", [b"synthetic-malformed-uid"])):
            payload = self.sync([RangeSearchIMAP([1, 2]), fake], "--max-pages", "3", rc=1)
        self.assertEqual(payload["stop_reason"], "malformed_metadata")
        self.assert_checkpoint(2, 2)

    def test_failed_fetch_and_changed_uidvalidity_keep_first_commit(self):
        for failing, reason in (
            (RangeSearchIMAP([3, 4], fail_uid=4), "fetch_failed"),
            (RangeSearchIMAP([3, 4], uidvalidity=b"43"), "invalid_cursor"),
            (RangeSearchIMAP([3, 4], uidvalidity=b"synthetic"), "invalid_cursor"),
        ):
            with self.subTest(reason=reason):
                payload = self.sync([RangeSearchIMAP([1, 2]), failing], "--max-pages", "4", rc=1)
                self.assertFalse(payload["success"])
                self.assertEqual(payload["pages"], 1)
                self.assertEqual(payload["stop_reason"], reason)
                self.assertEqual(payload["committed_cursor"], "uidvalidity:42;uid:2")
                self.assert_checkpoint(2, 2)

    def test_rollback_does_not_count_or_resume_after_failed_page(self):
        self.conn.executescript("""
            CREATE TRIGGER reject_later_page BEFORE UPDATE ON sync_checkpoints
            BEGIN SELECT RAISE(FAIL, 'synthetic failure'); END;
        """)
        payload = self.sync([RangeSearchIMAP([1, 2, 3, 4]) for _ in range(2)], "--max-pages", "3", rc=1)
        self.assertEqual(payload["stop_reason"], "batch_failed")
        self.assertEqual(payload["inserted"], 2)
        self.assertEqual(payload["failed"], 2)
        self.assertEqual(payload["fetched_cursor"], "uidvalidity:42;uid:4")
        self.assertEqual(payload["committed_cursor"], "uidvalidity:42;uid:2")
        self.assert_checkpoint(2, 2)

    def test_non_progressing_page_is_rejected_before_writes(self):
        page = fetch_batch(self.config, client_factory=lambda *_: RangeSearchIMAP([1, 2]))
        with mock.patch("mailplus_intelligence.live_adapter.fetch_batch", side_effect=[page, page]):
            payload = self.sync([], "--max-pages", "3", rc=1)
        self.assertEqual(payload["stop_reason"], "invalid_cursor")
        self.assertEqual(payload["pages"], 1)
        self.assert_checkpoint(2, 2)

    def test_invalid_page_budget_and_malformed_cursor_never_connect(self):
        for invalid in ("0", "-1", "11", "1.5"):
            with self.subTest(invalid=invalid):
                self.assertFalse(self.sync([], "--max-pages", invalid, rc=2)["ok"])
        for cursor in ("", "42;uid:1", "uidvalidity:42;uid:-1", "uidvalidity:42;uid:4294967296"):
            with self.subTest(cursor=cursor):
                self.assertFalse(self.sync([], "--cursor", cursor, rc=2)["ok"])
        self.assertIsNone(get_checkpoint(self.conn, "imap:INBOX"))


if __name__ == "__main__":
    unittest.main()
