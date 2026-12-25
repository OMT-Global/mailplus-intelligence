"""Search the recorded decisions for synthetic messages without reclassifying."""

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mailplus_intelligence.cli import main
from mailplus_intelligence.fixtures import load_metadata_fixture_corpus
from mailplus_intelligence.index_writer import search_messages
from mailplus_intelligence.schema import apply_all_migrations
from mailplus_intelligence.sqlite import connect_sqlite
from mailplus_intelligence.sync import SyncBatch, run_sync_batch


class TriageSearchTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(directory) / "index.db")
        self.conn = self.enterContext(contextlib.closing(connect_sqlite(self.path)))
        apply_all_migrations(self.conn)
        corpus = load_metadata_fixture_corpus("fixtures/mailplus_metadata")
        # Keep the timestamp and thread identical across different decisions.
        messages = tuple(
            dict(message, date=corpus.messages[0]["date"], subject="Receipt", labels=labels, flags=[])
            for message, labels in zip(corpus.messages, ([], ["project"], ["project"]))
        )
        result = run_sync_batch(self.conn, SyncBatch("fixture", "v1", messages))
        self.assertTrue(result.success)

    def search_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--db", self.path, "search", *args]), 0)
        return out.getvalue()

    def test_filters_precede_limit_and_preserve_tie_breaker_and_shape(self):
        args = ["--lane", "project", "--suppression", "allow", "--source-state", "present",
                "--keyword", "Receipt", "--limit", "1", "--json"]
        first, = json.loads(self.search_cli(*args))
        second, = json.loads(self.search_cli(*args, "--cursor", first["cursor"], "--explain"))
        self.assertEqual(first["locator_export_id"], "fixture-export-002")
        self.assertEqual(second["locator_export_id"], "fixture-export-003")
        self.assertNotIn("ingest_decision", first)
        self.assertEqual(second.pop("ingest_decision"), {
            "lane": "project",
            "thread_confidence": "high",
            "source_state": "present",
            "suppression_action": "allow",
            "extraction_eligible": True,
            "reason_codes": ["classification:noise_suppression", "human-project-context",
                             "project-operator-override"],
        })
        self.assertEqual(second.keys(), first.keys())
        self.assertEqual(search_messages(self.conn, lane="project", suppression="suppress"), [])

    def test_stored_state_and_suppression_are_independent_of_current_metadata(self):
        with self.conn:
            self.conn.execute("UPDATE messages SET subject = 'Project launch'")
            self.conn.execute("UPDATE ingest_decisions SET source_state = 'missing' WHERE lane = 'ignore_noise'")
        output = self.search_cli("--source-state", "missing", "--suppression", "suppress", "--explain")
        self.assertIn("Project launch", output)
        self.assertIn("lane=ignore_noise", output)
        self.assertIn("extraction_eligible=False", output)
        self.assertIn("receipt-label-folder-or-subject", output)
        self.assertEqual(search_messages(self.conn, source_state="deleted"), [])

    def test_absent_decision_does_not_mean_absent_source(self):
        with self.conn:
            self.conn.execute("DELETE FROM ingest_decisions WHERE lane = 'ignore_noise'")
        results = search_messages(self.conn, explain=True)
        self.assertEqual(len(results), 3)
        self.assertIsNone(results[0]["ingest_decision"])
        self.assertIn("No stored ingest decision.", self.search_cli("--explain"))
        self.assertEqual(len(search_messages(self.conn, source_state="present")), 2)
        self.assertEqual(search_messages(self.conn, source_state="missing"), [])
        self.conn.execute("DROP TABLE ingest_decisions")
        self.assertEqual(len(search_messages(self.conn)), 3)

    def test_known_reasons_survive_long_unknown_and_duplicate_prefixes(self):
        tail = "project-operator-override"
        known = "human-project-context"
        raw = "private," * 1000 + (known + ",") * 1000 + "x" * 100000 + "," + tail
        with self.conn:
            self.conn.execute("UPDATE ingest_decisions SET reason_codes = ?", (raw,))
        before = list(self.conn.iterdump())
        row, = json.loads(self.search_cli("--limit", "1", "--explain", "--json"))
        self.assertEqual(row["ingest_decision"]["reason_codes"], [known, tail])
        text = self.search_cli("--limit", "1", "--explain")
        self.assertIn(f"reasons: {known}, {tail}", text)
        self.assertNotIn("private", text)
        self.assertEqual(before, list(self.conn.iterdump()))

    def test_reason_allowlist_matches_ingest_examples(self):
        from mailplus_intelligence.classifier import LANE_RULES
        from mailplus_intelligence.index_writer import _REASON_CODES
        from mailplus_intelligence.ingest import prepare_ingest

        sample = load_metadata_fixture_corpus("fixtures/mailplus_metadata").messages[0]
        base = dict(sample, subject="Hello", labels=[], flags=[], headers={}, folder="Inbox")
        base["from"] = "friend@example.test"
        cases = [
            {}, {"labels": ["project"]}, {"flags": ["flagged"]},
            {"subject": "Newsletter", "headers": {"List-ID": "updates"}},
            {"subject": "Sale"}, {"subject": "Receipt"}, {"subject": "Shipping"},
            {"subject": "Status", "headers": {"Auto-Submitted": "auto-generated"}},
            {"from": "no-reply@example.test", "labels": ["bulk"]},
        ]
        cases.extend({"subject": words[0]} for _, words in LANE_RULES)
        observed = set()
        for changes in cases:
            decision, = prepare_ingest([dict(base, **changes)]).decisions
            observed.update(decision.reason_codes)
        self.assertEqual(observed, _REASON_CODES)

    def test_personal_reason_after_noise_and_conflicting_ids(self):
        known = "classification:no_rule_match"
        rule = "personal:v999999:r999999"
        for suffix, expected in ((rule, [known, rule]), (rule + "," + rule, [known, rule]),
                                 (rule + ",personal:v1:r1", [known]), (rule + "x", [known])):
            with self.subTest(suffix=suffix), self.conn:
                raw = "unknown," * 1000 + known + "," + suffix
                self.conn.execute("UPDATE ingest_decisions SET reason_codes = ?", (raw,))
                row, = search_messages(self.conn, limit=1, explain=True)
                self.assertEqual(row["ingest_decision"]["reason_codes"], expected)

    def test_explanation_excludes_free_text_and_duplicate_reasons(self):
        with self.conn:
            self.conn.execute(
                "UPDATE ingest_decisions SET lane = ?, reason_codes = ?",
                ("private@example.test", "private note," + "human-project-context," * 1000),
            )
        for args in ([], ["--json"]):
            output = self.search_cli("--limit", "1", "--explain", *args)
            self.assertNotIn("private", output)
            self.assertIn("unknown", output)
            self.assertEqual(output.count("human-project-context"), 1)

    def test_search_does_not_create_or_migrate_an_index(self):
        for name in ("missing", "legacy", "invalid"):
            path = Path(self.path).with_name(name + " #?.db")
            if name == "legacy":
                from mailplus_intelligence.schema import apply_schema_v0
                with contextlib.closing(sqlite3.connect(path)) as db:
                    apply_schema_v0(db)
            elif name == "invalid":
                path.write_bytes(b"not an index")
            before = path.read_bytes() if path.exists() else None
            out, err = io.StringIO(), io.StringIO()
            with self.subTest(name=name), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = main(["--db", str(path), "search", "--explain", "--json"])
                self.assertEqual(rc, 2)
                self.assertFalse(json.loads(err.getvalue())["ok"])
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(path.read_bytes() if path.exists() else None, before)

    def test_read_only_file_and_reserved_uri_characters(self):
        path = Path(self.path).with_name("copy #?.db")
        with contextlib.closing(sqlite3.connect(path)) as copy:
            self.conn.backup(copy)
            copy.execute("PRAGMA journal_mode = DELETE")
        path.chmod(0o400)
        before = path.read_bytes()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = main(["--db", str(path), "search", "--lane", "project", "--explain", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(json.loads(out.getvalue())), 2)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(path.stat().st_mode & 0o777, 0o400)

    def test_decisions_and_labels_share_one_snapshot(self):
        original = sqlite3.connect
        committed = False

        def interleave(sql):
            nonlocal committed
            if not committed and "FROM message_labels" in sql:
                with self.conn:
                    self.conn.execute("UPDATE labels SET name = 'replacement' WHERE name = 'project'")
                    self.conn.execute("UPDATE ingest_decisions SET lane = 'admin' WHERE lane = 'project'")
                committed = True

        def reader(*args, **kwargs):
            db = original(*args, **kwargs)
            db.set_trace_callback(interleave)
            return db

        with patch.object(sqlite3, "connect", reader):
            rows = json.loads(self.search_cli("--lane", "project", "--explain", "--json"))
        self.assertTrue(committed)
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertIn("project", row["labels"])
            self.assertEqual(row["ingest_decision"]["lane"], "project")
        self.assertEqual(json.loads(self.search_cli("--lane", "project", "--json")), [])

    def test_invalid_filters_fail_closed(self):
        for key in ("lane", "suppression", "source_state"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                search_messages(self.conn, **{key: ""})
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(main(["search", "--" + key.replace("_", "-"), "invalid", "--json"]), 2)
            self.assertFalse(json.loads(err.getvalue())["ok"])

    def test_bad_cursor_must_not_restart_or_truncate_filtered_pages(self):
        for cursor in ("", "|", "   |key", "|private-id", "2026-01-05T14:00:00Z|",
                       "2026-01-05T14:00:00Z| ", "not-a-date|private-id", "2026-02-31T12:00:00Z|key"):
            with self.subTest(cursor=cursor):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    status = main(["--db", self.path, "search", "--lane", "project", "--explain",
                                   "--limit", "1", "--json", "--cursor", cursor])
                self.assertEqual(status, 2)
                self.assertFalse(json.loads(err.getvalue())["ok"])
                self.assertNotIn("private-id", err.getvalue())
                self.assertEqual(out.getvalue(), "")

    def test_opaque_locator_and_legacy_dates_roundtrip(self):
        corpus = load_metadata_fixture_corpus("fixtures/mailplus_metadata")
        raw = corpus.messages[3]
        extra = dict(raw, locator=dict(raw["locator"], export_id="a|b"))
        self.assertTrue(run_sync_batch(self.conn, SyncBatch("fixture", "v2", (extra,))).success)
        for stamp in ("2026-01-05T14:00:00Z", "2026-01-05T14:00:00.123+01:00", "legacy date"):
            with self.conn:
                self.conn.execute("UPDATE messages SET sent_at = ?", (stamp,))
            first, = search_messages(self.conn, limit=1)
            self.assertEqual(first["cursor"], stamp + "|a|b")
            rest = search_messages(self.conn, cursor=first["cursor"], explain=True)
            self.assertEqual(len(rest), 3)
