"""Personal rules exercised against synthetic local mail only."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mailplus_intelligence.cli import main
from mailplus_intelligence.index_writer import search_messages
from mailplus_intelligence.schema import apply_all_migrations
from mailplus_intelligence.sqlite import connect_sqlite
from mailplus_intelligence.sync import SyncBatch, run_sync_batch


def message(uid, sender="Alex <Alex@example.test>", subject="Private note", labels=()):
    return {
        "fixture_id": str(uid), "message_id": f"<m{uid}@example.test>", "from": sender,
        "subject": subject, "date": "2026-01-01T00:00:00Z", "labels": list(labels),
        "mailbox": "mail", "folder": "Inbox",
        "locator": {"uid": str(uid), "account": "acct", "mailbox": "mail",
                    "folder": "Inbox", "export_id": f"private-{uid}"},
    }


class RuleTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = folder / "index.db"
        self.conn = self.enterContext(contextlib.closing(connect_sqlite(self.db)))
        apply_all_migrations(self.conn)
        self.path = folder / "test.json"
        self.rules = [
            {"id": 1, "match": "sender", "value": "alex@example.test", "lane": "vip"},
            {"id": 2, "match": "domain", "value": "example.test", "lane": "project"},
            {"id": 3, "match": "label", "value": "Atlas", "lane": "project"},
        ]
        self.write_rules()
        self.enterContext(patch.dict(os.environ, MPI_RULES_FILE=str(self.path)))

    def write_rules(self):
        self.path.write_text(json.dumps({"version": 7, "rules": self.rules}))

    def sync(self, *messages):
        result = run_sync_batch(self.conn, SyncBatch("fake", "1", messages))
        self.assertTrue(result.success, result)
        return search_messages(self.conn, explain=True)

    def preview(self, *args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["rules", "preview", "--file", str(self.path), "--db", str(self.db), *args])
        self.assertEqual(code, expected)
        text = out.getvalue() + err.getvalue()
        for private in ("Private note", "example.test", "private-", str(self.path)):
            self.assertNotIn(private, text)
        return json.loads(text) if "--json" in args else text

    def test_precedence_display_names_domains_and_explanation(self):
        rows = self.sync(
            message(1, labels=["atlas"]), message(2, "other@example.test"),
            message(3, "other@sub.example.test"), message(4, "other@falseexample.test"),
            message(5, "other@outside.test", labels=["ATLAS"]),
            message(6, "other@example.test.invalid"),
        )
        decisions = [row["ingest_decision"] for row in rows]
        self.assertEqual([d["lane"] for d in decisions],
                         ["vip", "project", "review_needed", "review_needed", "project", "review_needed"])
        self.assertIn("personal:v7:r1", decisions[0]["reason_codes"])
        self.assertIn("personal:v7:r3", decisions[4]["reason_codes"])

    def test_suppression_and_explicit_review_win_over_vip(self):
        rows = self.sync(message(1, subject="Receipt"), message(2, labels=["important"]),
                         message(3, subject="Newsletter"), message(4, labels=["project"]))
        for row in rows[:3]:
            decision = row["ingest_decision"]
            self.assertFalse(decision["extraction_eligible"])
            self.assertNotIn("personal:v7:r1", decision["reason_codes"])
        self.assertEqual(rows[3]["ingest_decision"]["lane"], "project")

    def test_activation_disabling_and_replay_preserve_existing_decisions(self):
        with patch.dict(os.environ, MPI_RULES_FILE=""):
            self.sync(message(1))
        self.sync(message(1), message(2))
        with patch.dict(os.environ, MPI_RULES_FILE=""):
            rows = self.sync(message(1), message(2), message(3))
        self.assertEqual([row["ingest_decision"]["lane"] for row in rows],
                         ["review_needed", "vip", "review_needed"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM promotion_queue").fetchone()[0], 0)

    def test_preview_is_bounded_repeatable_and_read_only(self):
        with patch.dict(os.environ, MPI_RULES_FILE=""):
            self.sync(message(1), message(2), message(3, subject="Receipt"))
        before = list(self.conn.iterdump())
        report = self.preview("--json", "--limit", "1", "--folder", "Inbox")
        self.assertEqual(report, self.preview("--json", "--limit", "1"))
        self.assertEqual(report["total"], 3)
        self.assertEqual(report["eligibility_changes"], 2)
        self.assertEqual(report["sample"], [{"reference": "m1", "rule": "personal:v7:r1"}])
        self.assertEqual(self.preview("--json", "--folder", "Other")["total"], 0)
        self.assertIn("review_needed -> vip: 2", self.preview())
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_invalid_rules_rejected_without_changes_or_diagnostic_leaks(self):
        before = list(self.conn.iterdump())
        for fields in ({"id": 4, "lane": "project"}, {"value": "other@example.test"},
                       {"unknown": 2}, {"value": "a@invalid"}, {"id": True}):
            self.rules.append({**self.rules[0], **fields})
            self.write_rules()
            self.rules.pop()
            with self.assertRaises(ValueError):
                self.sync(message(1))
            self.assertFalse(self.preview("--json", expected=2)["ok"])
        self.path.write_text('{"version":1,"version":2,"rules":[]}')
        self.assertFalse(self.preview("--json", expected=2)["ok"])
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_invalid_rules_block_bootstrap_and_replay_respects_new_hold(self):
        self.sync(message(1))
        row, = self.sync(message(1, labels=["needs-review"]))
        self.assertFalse(row["ingest_decision"]["extraction_eligible"])
        new_db = self.db.with_name("new.db")
        self.path.write_text("{}")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["seed", "--db", str(new_db)]), 2)
        self.assertFalse(new_db.exists())
