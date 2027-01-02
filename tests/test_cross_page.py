"""Synthetic incremental threading scenarios without fixture thread hints."""

import unittest

from mailplus_intelligence.index_writer import search_messages
from mailplus_intelligence.queue import decide, enqueue_candidate, get_item, get_review_history
from mailplus_intelligence.schema import apply_all_migrations
from mailplus_intelligence.sqlite import connect_sqlite
from mailplus_intelligence.sync import SyncBatch, get_checkpoint, run_sync_batch


def message(uid, *, mid=None, parent=None, account="demo", folder="Inbox"):
    return {
        "fixture_id": str(uid),
        "message_id": f"<m{mid or uid}@example.test>",
        "subject": "Project kickoff",
        "from": "sender@example.test",
        "date": "2026-01-01T00:00:00Z",
        "mailbox": folder,
        "folder": folder,
        "references": [f"<m{parent}@example.test>"] if parent else [],
        "in_reply_to": f"<m{parent}@example.test>" if parent else None,
        "locator": {"account": account, "mailbox": folder, "folder": folder,
                    "uid": str(uid), "export_id": f"ref-{uid}"},
    }


class CrossPageTests(unittest.TestCase):
    def database(self):
        db = connect_sqlite()
        self.addCleanup(db.close)
        apply_all_migrations(db)
        return db

    def sync(self, db, *messages):
        result = run_sync_batch(db, SyncBatch("demo", "page-" + messages[-1]["fixture_id"], messages))
        self.assertTrue(result.success, result)
        return result

    def keys(self, db):
        rows = db.execute("""
            SELECT m.locator_export_id, t.thread_key, d.thread_key
            FROM messages m JOIN threads t ON t.id=m.thread_id
            LEFT JOIN ingest_decisions d ON d.locator_export_id=m.locator_export_id
        """).fetchall()
        for _, thread, decision in rows:
            self.assertEqual(thread, decision)
        return {locator: key for locator, key, _ in rows}

    def test_split_reversed_chain_and_replay_match_one_page(self):
        parent = message(1, folder="Sent")
        child = message(2, parent=1)
        reply = message(3, parent=2)
        reply["references"].insert(0, parent["message_id"])
        control = self.database()
        self.sync(control, parent, child, reply)
        expected = self.keys(control)
        self.assertEqual(len(set(expected.values())), 1)
        for order in ((parent, child, reply), (reply, child, parent), (parent, reply, child)):
            db = self.database()
            for item in order:
                self.sync(db, item)
            self.assertEqual(self.keys(db), expected)
            self.assertEqual(self.sync(db, child).unchanged, 1)
            self.assertEqual(self.keys(db), expected)
            self.assertEqual(len(search_messages(db, thread_key=expected["ref-1"])), 3)

    def test_distinct_copies_subject_and_account_boundaries(self):
        db = self.database()
        self.sync(db, message(1), message(2), message(3, mid=1, account="other"))
        self.sync(db, message(4, mid=1, folder="Archive"), message(5, parent=1))
        keys = self.keys(db)
        self.assertEqual(len(keys), 5)
        self.assertEqual(keys["ref-1"], keys["ref-4"])
        self.assertEqual(keys["ref-1"], keys["ref-5"])
        self.assertEqual(len(set(keys.values())), 3)

    def test_conflicts_do_not_bridge_unrelated_threads(self):
        db = self.database()
        child = message(3, parent=1)
        child["references"] = ["<m2@example.test>"]
        self.sync(db, message(1), message(2), child)
        self.assertEqual(len(set(self.keys(db).values())), 3)
        decision = db.execute("""
            SELECT thread_confidence, extraction_eligible FROM ingest_decisions
            WHERE locator_export_id='ref-3'
        """).fetchone()
        self.assertEqual(tuple(decision), ("review-needed", 0))

    def test_missing_parent_and_cyclic_links(self):
        db = self.database()
        reply = message(3, parent=2)
        reply["references"].insert(0, "<m1@example.test>")
        self.sync(db, message(1), reply)
        self.assertEqual(len(set(self.keys(db).values())), 1)
        self.sync(db, message(2, parent=1))
        self.assertEqual(len(set(self.keys(db).values())), 1)
        self.sync(db, message(4, parent=5), message(5, parent=4))
        self.assertEqual(len(set(self.keys(db).values())), 3)
        count = db.execute(
            "SELECT count(*) FROM ingest_decisions WHERE thread_confidence = 'review-needed'"
        ).fetchone()[0]
        self.assertEqual(count, 2)

    def test_retired_reviewed_key_resolves_by_evidence_without_rewriting_history(self):
        db = self.database()
        self.sync(db, message(2, parent=1))
        old_key = self.keys(db)["ref-2"]
        item = enqueue_candidate(db, {
            "artifact_type": "thread_summary", "source_thread_key": old_key,
            "source_message_ids": ["<m2@example.test>"], "source_locators": ["ref-2"],
            "evidence_refs": ["ref-2"], "summary": "Project kickoff", "confidence": "high",
            "review_status": "candidate", "provenance": "deterministic",
            "extractor_version": "example", "model_version": None,
            "rule_version": "example", "created_at": "2026-01-01T00:00:00Z",
        })
        decide(db, item, "approved", reviewer_identity="demo", expected_revision=0)
        before = get_item(db, item), get_review_history(db, item)
        self.sync(db, message(1))
        current = self.keys(db)["ref-1"]
        self.assertNotEqual(old_key, current)
        self.assertEqual(search_messages(db, thread_key=old_key), search_messages(db, thread_key=current))
        self.assertEqual((get_item(db, item), get_review_history(db, item)), before)

    def test_dry_run_and_failure_preserve_old_membership_and_checkpoint(self):
        db = self.database()
        self.sync(db, message(2, parent=1))
        before = self.keys(db), get_checkpoint(db, "demo")
        batch = SyncBatch("demo", "v2", (message(1),))
        self.assertTrue(run_sync_batch(db, batch, dry_run=True).success)
        self.assertEqual((self.keys(db), get_checkpoint(db, "demo")), before)
        db.executescript("""
            CREATE TRIGGER fail_page BEFORE UPDATE ON sync_checkpoints
            BEGIN SELECT RAISE(ABORT, 'synthetic rollback'); END;
        """)
        self.assertFalse(run_sync_batch(db, batch).success)
        self.assertEqual((self.keys(db), get_checkpoint(db, "demo")), before)
