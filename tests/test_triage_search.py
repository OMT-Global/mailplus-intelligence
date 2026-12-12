"""Search the recorded decisions for synthetic messages without reclassifying."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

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

    def test_invalid_filters_fail_closed(self):
        for key in ("lane", "suppression", "source_state"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                search_messages(self.conn, **{key: ""})
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(main(["search", "--" + key.replace("_", "-"), "invalid", "--json"]), 2)
            self.assertFalse(json.loads(err.getvalue())["ok"])
