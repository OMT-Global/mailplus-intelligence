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

    def test_personal_precedence_over_classifier_and_attribution(self):
        self.rules.append({"id": 4, "match": "label", "value": "Zen", "lane": "project"})
        self.write_rules()
        # Subject, sender, labels, baseline, projected lane, winning rule.
        cases = [
            ("Legal", "alex", [], "legal", "vip", 1),
            ("Flight", "alex", [], "travel", "vip", 1),
            ("Invoice", "alex", [], "financial", "vip", 1),
            ("Access", "alex", ["Atlas"], "admin", "vip", 1),
            ("Project", "alex", [], "project", "vip", 1),
            ("Decision today", "other", ["Zen", "ATLAS"], "vip", "project", 3),
            ("Decision today", "other", [], "vip", "project", 2),
        ]

        def batch(offset):
            return [message(offset + i, f"{sender}@example.test", subject, labels)
                    for i, (subject, sender, labels, *_) in enumerate(cases, 1)]

        with patch.dict(os.environ, MPI_RULES_FILE=""):
            self.sync(*batch(0))
        before = list(self.conn.iterdump())
        report = self.preview("--json")
        self.assertEqual(list(self.conn.iterdump()), before)
        self.assertEqual(report["total"], len(cases))
        self.assertEqual(report["eligibility_changes"], 0)
        self.assertEqual(report["sample"], [
            {"reference": f"m{i}", "rule": f"personal:v7:r{rid}"}
            for i, (*_, rid) in enumerate(cases, 1)
        ])
        self.assertEqual(report["transitions"], [
            {"old": lane, "new": "vip", "count": 1}
            for lane in ("admin", "financial", "legal", "project", "travel")
        ] + [{"old": "vip", "new": "project", "count": 2}])

        # Ingest new locators; a replay must not be used to simulate arrival.
        rows = {r["locator_export_id"]: r["ingest_decision"] for r in self.sync(*batch(10))}
        for i, (*_, old, new, rid) in enumerate(cases, 1):
            self.assertEqual(rows[f"private-{i}"]["lane"], old)
            decision = rows[f"private-{10 + i}"]
            self.assertEqual(decision["lane"], new)
            self.assertTrue(decision["extraction_eligible"])
            self.assertIn(f"classification:{old}_metadata_rule", decision["reason_codes"])
            self.assertIn(f"personal:v7:r{rid}", decision["reason_codes"])

    def test_suppression_and_explicit_review_win_over_vip(self):
        rows = self.sync(message(1, subject="Receipt"), message(2, labels=["important"]),
                         message(3, subject="Newsletter"), message(4, labels=["project"]))
        for row in rows[:3]:
            decision = row["ingest_decision"]
            self.assertFalse(decision["extraction_eligible"])
            self.assertNotIn("personal:v7:r1", decision["reason_codes"])
        self.assertEqual(rows[3]["ingest_decision"]["lane"], "project")

    def test_padded_restrictive_labels_block_personal_rules_and_replay(self):
        labels = ["important", "needs-review", "financial", "legal", "receipt"]
        self.sync(message(1))
        self.sync(*(message(i, labels=[f"\t{label.upper()} ", "Atlas"])
                    for i, label in enumerate(labels, 1)))
        for i, label in enumerate(labels, 1):
            action, eligible, reasons = self.conn.execute(
                "SELECT suppression_action, extraction_eligible, reason_codes "
                "FROM ingest_decisions WHERE locator_export_id = ?", (f"private-{i}",)
            ).fetchone()
            self.assertEqual(action, "suppress" if label == "receipt" else "review_needed")
            self.assertFalse(eligible)
            self.assertNotIn("personal:", reasons)
        before = list(self.conn.iterdump())
        report = self.preview("--json")
        self.assertEqual(report["total"], len(labels))
        self.assertEqual(report["sample"], [])
        self.assertEqual(report["eligibility_changes"], 0)
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_trimming_holds_does_not_create_project_permission(self):
        rows = self.sync(message(1, labels=[" project ", "important"]),
                         message(2, labels=[" project ", " receipt "]),
                         message(3, labels=["PrOjEcT", "important"]))
        first, second, exact = [r["ingest_decision"] for r in rows]
        for decision in (first, second):
            self.assertFalse(decision["extraction_eligible"])
            self.assertNotIn("project-operator-override", decision["reason_codes"])
        self.assertEqual(exact["lane"], "project")
        self.assertIn("project-operator-override", exact["reason_codes"])

    def test_activation_disabling_and_replay_preserve_existing_decisions(self):
        with patch.dict(os.environ, MPI_RULES_FILE=""):
            self.sync(message(1))
        self.sync(message(1), message(2))
        with patch.dict(os.environ, MPI_RULES_FILE=""):
            rows = self.sync(message(1), message(2), message(3))
        self.assertEqual([row["ingest_decision"]["lane"] for row in rows],
                         ["review_needed", "vip", "review_needed"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM promotion_queue").fetchone()[0], 0)

    def test_batch_decision_uses_last_record_for_each_new_locator(self):
        # Interleaved updates must not turn an earlier row into a saved decision.
        outside = "other@outside.test"
        batch = SyncBatch("fake", "2", (
            message(1), message(2, outside), message(3, labels=["important"]),
            message(4, outside, labels=["Atlas"]), message(5),
            message(1, outside), message(2), message(3, outside, labels=["Atlas"]),
            message(4), message(5, labels=["important"]),
        ))
        result = run_sync_batch(self.conn, batch)
        self.assertTrue(result.success, result)
        self.assertEqual(result.accounted, 10)
        rows = self.conn.execute(
            "SELECT locator_export_id, lane, extraction_eligible, reason_codes "
            "FROM ingest_decisions ORDER BY locator_export_id"
        )
        actual = [
            (key, lane, eligible, [c for c in codes.split(",") if c.startswith("personal:")])
            for key, lane, eligible, codes in rows
        ]
        self.assertEqual(actual, [
            ("private-1", "review_needed", 0, []),
            ("private-2", "vip", 1, ["personal:v7:r1"]),
            ("private-3", "project", 1, ["personal:v7:r3"]),
            ("private-4", "vip", 1, ["personal:v7:r1"]),
            ("private-5", "review_needed", 0, []),
        ])

    def test_batch_replay_compares_final_record_to_pre_batch_decision(self):
        self.sync(message(1))
        with patch.dict(os.environ, MPI_RULES_FILE=""):
            row, = self.sync(
                {**message(1, labels=["important"]), "fixture_id": "intermediate"},
                message(1),
            )
        decision = row["ingest_decision"]
        self.assertEqual(decision["lane"], "vip")
        self.assertTrue(decision["extraction_eligible"])
        self.assertIn("personal:v7:r1", decision["reason_codes"])

    def test_existing_locator_without_decision_is_not_a_new_arrival(self):
        with patch.dict(os.environ, MPI_RULES_FILE=""):
            self.sync(message(1))
        with self.conn:
            self.conn.execute("DELETE FROM ingest_decisions")
        old, fresh = self.sync(message(1), message(2))
        self.assertEqual(old["ingest_decision"]["lane"], "review_needed")
        self.assertFalse(old["ingest_decision"]["extraction_eligible"])
        self.assertEqual(fresh["ingest_decision"]["lane"], "vip")

    def test_changed_sender_does_not_inherit_vip_or_pick_up_another_rule(self):
        self.sync(message(1))
        row, = self.sync(message(1, "other@example.test"))
        decision = row["ingest_decision"]
        self.assertEqual(decision["lane"], "review_needed")
        self.assertFalse(decision["extraction_eligible"])
        self.assertEqual(decision["reason_codes"], ["classification:no_rule_match"])

    def test_removed_matching_label_does_not_retain_personal_eligibility(self):
        sender = "other@outside.test"
        self.sync(message(1, sender, labels=["Atlas"]))
        with patch.dict(os.environ, MPI_RULES_FILE=""):
            row, = self.sync(message(1, sender))
        self.assertEqual(row["ingest_decision"]["lane"], "review_needed")
        self.assertFalse(row["ingest_decision"]["extraction_eligible"])

    def test_rule_replay_ignores_case_label_order_and_display_name(self):
        self.sync(message(1, labels=["Atlas", "other"]))
        with patch.dict(os.environ, MPI_RULES_FILE=""):
            row, = self.sync(message(1, "Updated <alex@example.test>", labels=["OTHER", "atlas"]))
        self.assertIn("personal:v7:r1", row["ingest_decision"]["reason_codes"])

    def test_preview_counts_incomplete_and_ambiguous_messages_once(self):
        other = message(7)
        other["folder"] = other["locator"]["folder"] = "Other"
        self.sync(*(message(i) for i in range(1, 7)), other)
        self.conn.executescript("""
            DELETE FROM ingest_decisions WHERE locator_export_id IN ('private-1', 'private-7');
            DELETE FROM message_participants WHERE message_id IN (1, 2) AND role = 'from';
            INSERT INTO participants (email) VALUES ('second@example.test');
            INSERT INTO message_participants (message_id, participant_id, role)
                SELECT 3, id, 'from' FROM participants WHERE email = 'second@example.test';
            UPDATE ingest_decisions SET source_state = 'missing' WHERE locator_export_id = 'private-4';
            UPDATE ingest_decisions SET source_state = 'deleted' WHERE locator_export_id = 'private-5';
            INSERT INTO message_participants (message_id, participant_id, role)
                SELECT 6, id, 'cc' FROM participants WHERE email = 'second@example.test';
        """)
        before = list(self.conn.iterdump())
        report = self.preview("--json", "--folder", "Inbox", "--limit", "1")
        self.assertEqual(report["total"], 1)
        self.assertEqual(report["excluded"], 3)
        self.assertEqual(report["sample"], [{"reference": "m6", "rule": "personal:v7:r1"}])
        self.assertEqual(report["transitions"], [{"old": "vip", "new": "vip", "count": 1}])
        self.assertEqual(report["eligibility_changes"], 0)
        self.assertEqual(self.preview("--json")["excluded"], 4)
        self.assertIn("Excluded: 3", self.preview("--folder", "Inbox"))
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_preview_distinguishes_unclassified_index_from_empty_folder(self):
        self.sync(message(1), message(2))
        self.conn.execute("DELETE FROM ingest_decisions")
        self.conn.commit()
        before = list(self.conn.iterdump())
        for folder, excluded in (("Inbox", 2), ("Other", 0)):
            report = self.preview("--json", "--folder", folder)
            self.assertEqual(report["total"], 0)
            self.assertEqual(report["excluded"], excluded)
            self.assertEqual(report["transitions"], [])
            self.assertEqual(report["sample"], [])
            self.assertIn(f"Excluded: {excluded}", self.preview("--folder", folder))
        self.assertEqual(list(self.conn.iterdump()), before)

    def run_with_rules(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--db", str(self.db), *args])
        self.assertEqual(code, 0)
        text = out.getvalue() + err.getvalue()
        for private in ("Private note", "example.test", "private-", str(self.path)):
            self.assertNotIn(private, text)
        return json.loads(text) if "--json" in args else text

    def test_sync_applies_snapshot_even_if_file_changes_during_fetch(self):
        def fetch(*args, **kwargs):
            self.path.write_text('{"version":8,"rules":[]}')
            return SyncBatch("fake", "1", (message(1),))

        with patch("mailplus_intelligence.live_adapter.load_live_config"), \
                patch("mailplus_intelligence.live_adapter.fetch_batch", side_effect=fetch):
            report = self.run_with_rules("--json", "sync", "run")
            row, = search_messages(self.conn, explain=True)
            self.assertIn("personal:v7:r1", row["ingest_decision"]["reason_codes"])
            self.assertEqual(report["rules"], {"enabled": True, "version": 7, "count": 3})
            self.assertEqual(self.preview("--json")["rules"], {"enabled": True, "version": 8, "count": 0})
            self.assertIn("version=8 count=0", self.preview())
            self.assertIn("version=8 count=0", self.run_with_rules("sync", "run", "--dry-run"))

    def test_disabled_rules_cannot_be_enabled_mid_sync(self):
        def fetch(*args, **kwargs):
            os.environ["MPI_RULES_FILE"] = str(self.path)
            return SyncBatch("fake", "1", (message(1),))

        with patch.dict(os.environ, MPI_RULES_FILE=""), \
                patch("mailplus_intelligence.live_adapter.load_live_config"), \
                patch("mailplus_intelligence.live_adapter.fetch_batch", side_effect=fetch):
            report = self.run_with_rules("--json", "sync", "run")
        row, = search_messages(self.conn, explain=True)
        self.assertEqual(row["ingest_decision"]["lane"], "review_needed")
        self.assertEqual(report["rules"], {"enabled": False, "version": None, "count": 0})

    def test_seed_uses_snapshot_even_if_file_removed_during_setup(self):
        from mailplus_intelligence.cli import _setup_db

        def setup(db):
            self.path.unlink()
            return _setup_db(db)

        with patch("mailplus_intelligence.cli._setup_db", side_effect=setup):
            report = self.run_with_rules("--json", "seed")
        self.assertEqual(report["rules"], {"enabled": True, "version": 7, "count": 3})
        self.write_rules()
        self.assertIn("version=7 count=3", self.run_with_rules("seed"))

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

    def test_preview_removal_uses_baseline_without_rewriting_history(self):
        self.sync(message(1), message(2, subject="Flight"), message(3, labels=["important"]))
        before = list(self.conn.iterdump())
        self.path.write_text(json.dumps({"version": 8, "rules": []}))
        report = self.preview("--json")
        self.assertIn({"old": "vip", "new": "review_needed", "count": 1}, report["transitions"])
        self.assertIn({"old": "vip", "new": "travel", "count": 1}, report["transitions"])
        self.assertEqual(report["eligibility_changes"], 1)
        self.assertEqual(report["sample"], [])
        self.assertEqual(list(self.conn.iterdump()), before)

    def test_preview_unmatched_replacement_counts_loss_of_eligibility(self):
        self.sync(message(1, "other@example.test"))
        before = list(self.conn.iterdump())
        self.path.write_text(json.dumps({"version": 8, "rules": [self.rules[0]]}))
        report = self.preview("--json")
        self.assertEqual(report["transitions"], [{"old": "project", "new": "review_needed", "count": 1}])
        self.assertEqual(report["eligibility_changes"], 1)
        self.assertEqual(list(self.conn.iterdump()), before)
