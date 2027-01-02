"""Tests for validated, idempotent dry-run promotion exports."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mailplus_intelligence.cli import main
from mailplus_intelligence.exporters import (
    ExportEligibilityError,
    export_approved_candidates,
)
from mailplus_intelligence.queue import (
    ReviewDecisionError,
    decide,
    enqueue_candidate,
    get_item,
    get_outbox,
    get_queue,
    mark_outbox_exported,
    mark_outbox_failed,
    mark_outbox_rolled_back,
    reserve_outbox,
)
from mailplus_intelligence.schema import apply_all_migrations
from mailplus_intelligence.sqlite import connect_sqlite


def _artifact(artifact_id: str, artifact_type: str = "obligation") -> dict[str, object]:
    return {
        "artifact_id": artifact_id,
        "artifact_type": artifact_type,
        "source_thread_key": "thread-a",
        "source_message_ids": [f"<{artifact_id}@example.test>"],
        "source_locators": [f"fixture-export-{artifact_id}"],
        "evidence_refs": ["subject"],
        "summary": f"Summary for {artifact_id}.",
        "confidence": "high",
        "review_status": "candidate",
        "provenance": "deterministic",
        "extractor_version": "metadata-extractor-v1",
        "model_version": None,
        "rule_version": "metadata-rules-v1",
        "created_at": "2026-01-10T10:00:00Z",
    }


class DryRunExporterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = connect_sqlite()
        apply_all_migrations(self.conn)

    def tearDown(self) -> None:
        self.conn.close()

    def _review(
        self,
        artifact_id: str,
        decision: str,
        *,
        expected_revision: int = 0,
        corrected_summary: str | None = None,
        notes: str | None = None,
    ) -> None:
        decide(
            self.conn,
            artifact_id,
            decision,
            reviewer_notes=notes,
            corrected_summary=corrected_summary,
            reviewer_identity="reviewer@example.test",
            expected_revision=expected_revision,
        )

    def test_exports_approved_and_corrected_only(self) -> None:
        for artifact_id in ("approved", "corrected", "rejected"):
            enqueue_candidate(self.conn, _artifact(artifact_id))
        self._review("approved", "approved")
        self._review("corrected", "corrected", corrected_summary="Corrected summary.")
        self._review("rejected", "rejected")

        with tempfile.TemporaryDirectory() as tmp:
            artifacts = export_approved_candidates(
                get_queue(self.conn),
                tmp,
                connection=self.conn,
            )

        self.assertEqual({artifact.artifact_id for artifact in artifacts}, {"approved", "corrected"})

    def test_artifact_and_manifest_include_complete_provenance(self) -> None:
        enqueue_candidate(self.conn, _artifact("approved"))
        self._review("approved", "approved", notes="Confirmed")

        with tempfile.TemporaryDirectory() as tmp:
            artifacts = export_approved_candidates(
                [get_item(self.conn, "approved")],
                tmp,
                connection=self.conn,
            )
            payload = json.loads(artifacts[0].content)
            manifest = json.loads((Path(tmp) / "export-manifest.json").read_text())
            self.assertTrue((Path(tmp) / artifacts[0].target_path).exists())

        self.assertEqual(payload["source_message_ids"], ["<approved@example.test>"])
        self.assertEqual(payload["evidence_refs"], ["subject"])
        self.assertEqual(payload["provenance"], "deterministic")
        self.assertEqual(payload["extractor_version"], "metadata-extractor-v1")
        self.assertEqual(payload["rule_version"], "metadata-rules-v1")
        self.assertEqual(payload["original_summary"], "Summary for approved.")
        self.assertEqual(payload["reviewer_identity"], "reviewer@example.test")
        self.assertNotIn("reviewer_notes", payload)
        self.assertEqual(manifest["artifact_count"], 1)
        self.assertEqual(manifest["artifacts"][0]["artifact_revision"], 1)
        self.assertTrue(manifest["artifacts"][0]["outbox_id"])
        self.assertTrue(manifest["artifacts"][0]["idempotency_key"])

    def test_corrected_summary_is_exported_without_mutating_original(self) -> None:
        enqueue_candidate(self.conn, _artifact("corrected", "thread_summary"))
        self._review(
            "corrected",
            "corrected",
            corrected_summary="Corrected: Atlas launched with Alice.",
        )

        with tempfile.TemporaryDirectory() as tmp:
            artifacts = export_approved_candidates(
                [get_item(self.conn, "corrected")],
                tmp,
                connection=self.conn,
            )

        self.assertIn("Corrected: Atlas", artifacts[0].content)
        self.assertEqual(get_item(self.conn, "corrected").summary, "Summary for corrected.")

    def test_repeated_export_reuses_one_outbox_identity(self) -> None:
        enqueue_candidate(self.conn, _artifact("approved"))
        self._review("approved", "approved")
        item = get_item(self.conn, "approved")

        with tempfile.TemporaryDirectory() as tmp:
            first = export_approved_candidates([item], tmp, connection=self.conn)[0]
            second = export_approved_candidates([item], tmp, connection=self.conn)[0]

        self.assertEqual(first.outbox_id, second.outbox_id)
        self.assertEqual(first.idempotency_key, second.idempotency_key)
        count = self.conn.execute("SELECT COUNT(*) FROM export_outbox").fetchone()[0]
        self.assertEqual(count, 1)

    def test_exported_target_mismatch_fails_without_overwriting(self) -> None:
        enqueue_candidate(self.conn, _artifact("approved"))
        self._review("approved", "approved")
        item = get_item(self.conn, "approved")

        with tempfile.TemporaryDirectory() as tmp:
            exported = export_approved_candidates([item], tmp, connection=self.conn)[0]
            target = Path(tmp) / exported.target_path
            target.write_text("external change", encoding="utf-8")

            with self.assertRaisesRegex(ExportEligibilityError, "missing or changed"):
                export_approved_candidates([item], tmp, connection=self.conn)

            self.assertEqual(target.read_text(encoding="utf-8"), "external change")
            self.assertEqual(get_outbox(self.conn, exported.outbox_id).state, "exported")

    def test_atomic_write_failure_leaves_no_partial_target_and_marks_failed(self) -> None:
        enqueue_candidate(self.conn, _artifact("approved"))
        self._review("approved", "approved")

        with tempfile.TemporaryDirectory() as tmp, mock.patch(
            "mailplus_intelligence.exporters.os.replace",
            side_effect=OSError("synthetic replace failure"),
        ):
            with self.assertRaisesRegex(OSError, "synthetic replace failure"):
                export_approved_candidates(
                    [get_item(self.conn, "approved")],
                    tmp,
                    connection=self.conn,
                )
            outbox = self.conn.execute(
                "SELECT * FROM export_outbox WHERE artifact_id = 'approved'"
            ).fetchone()
            self.assertEqual(outbox["state"], "failed")
            self.assertFalse(any(path.is_file() for path in Path(tmp).rglob("*")))

    def test_export_rejects_queue_snapshot_that_differs_from_review_event(self) -> None:
        enqueue_candidate(self.conn, _artifact("corrected"))
        self._review(
            "corrected",
            "corrected",
            corrected_summary="Reviewed correction.",
        )
        self.conn.execute("DROP TRIGGER promotion_queue_review_snapshot_consistent")
        self.conn.execute(
            "UPDATE promotion_queue SET corrected_summary = 'unreviewed mutation' "
            "WHERE artifact_id = 'corrected'"
        )
        self.conn.commit()

        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(
            ExportEligibilityError,
            "matching latest review decision",
        ):
            export_approved_candidates(
                [get_item(self.conn, "corrected")],
                tmp,
                connection=self.conn,
            )

    def test_stale_approved_snapshot_cannot_export(self) -> None:
        enqueue_candidate(self.conn, _artifact("stale"))
        self._review("stale", "approved")
        stale_item = get_item(self.conn, "stale")
        self._review(
            "stale",
            "corrected",
            expected_revision=1,
            corrected_summary="New correction.",
        )

        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ExportEligibilityError):
            export_approved_candidates([stale_item], tmp, connection=self.conn)

    def test_incomplete_legacy_provenance_cannot_export(self) -> None:
        self.conn.execute(
            """
            INSERT INTO promotion_queue (
              artifact_id, artifact_type, source_message_ids, source_locators,
              evidence_refs, source_thread_key, summary, confidence, provenance,
              extractor_version, artifact_created_at, initial_review_status,
              review_status, revision, latest_review_event_id, reviewer_identity,
              queued_at, decided_at
            ) VALUES (
              'legacy', 'obligation', '[]', '["legacy-locator"]', '["subject"]',
              'legacy-thread', 'Legacy', 'medium', 'legacy', 'legacy-unknown',
              '2026-01-01T00:00:00Z', 'candidate', 'approved', 1,
              'legacy-event', 'legacy-migration', '2026-01-01T00:00:00Z',
              '2026-01-01T01:00:00Z'
            )
            """
        )
        self.conn.execute(
            """
            INSERT INTO review_events (
              event_id, artifact_id, artifact_revision, event_type, prior_status,
              new_status, reviewer_identity, occurred_at
            ) VALUES (
              'legacy-event', 'legacy', 1, 'review.legacy_backfill', 'candidate',
              'approved', 'legacy-migration', '2026-01-01T01:00:00Z'
            )
            """
        )
        self.conn.commit()

        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ExportEligibilityError):
            export_approved_candidates(
                [get_item(self.conn, "legacy")],
                tmp,
                connection=self.conn,
            )

    def test_rollback_decision_updates_and_completes_outbox(self) -> None:
        enqueue_candidate(self.conn, _artifact("approved"))
        self._review("approved", "approved")
        with tempfile.TemporaryDirectory() as tmp:
            artifact = export_approved_candidates(
                [get_item(self.conn, "approved")],
                tmp,
                connection=self.conn,
            )[0]

        self._review(
            "approved",
            "rollback_needed",
            expected_revision=1,
            notes="The source decision was superseded.",
        )
        outbox = get_outbox(self.conn, artifact.outbox_id)
        self.assertEqual(outbox.state, "rollback_needed")
        self.assertEqual(outbox.rollback_note, "The source decision was superseded.")

        outbox = mark_outbox_rolled_back(self.conn, artifact.outbox_id)
        self.assertEqual(outbox.state, "rolled_back")
        self.assertIsNotNone(outbox.rolled_back_at)

    def test_newer_correction_blocks_a_planned_older_revision(self) -> None:
        enqueue_candidate(self.conn, _artifact("approved"))
        self._review("approved", "approved")
        item = get_item(self.conn, "approved")
        outbox = reserve_outbox(
            self.conn,
            item,
            export_type="obligation_proposal",
            target_key="memory/obligations/approved.json",
            content_hash="content-hash",
            rollback_note="Delete the dry-run file.",
        )

        self._review(
            "approved",
            "corrected",
            expected_revision=1,
            corrected_summary="Superseding correction.",
        )

        self.assertEqual(get_outbox(self.conn, outbox.outbox_id).state, "rollback_needed")
        with self.assertRaises(ReviewDecisionError):
            mark_outbox_exported(self.conn, outbox.outbox_id)

        with tempfile.TemporaryDirectory() as tmp:
            corrected = export_approved_candidates(
                [get_item(self.conn, "approved")],
                tmp,
                connection=self.conn,
            )[0]
        self.assertNotEqual(corrected.target_path, outbox.target_key)
        self.assertIn("-r2.json", corrected.target_path)

    def test_outbox_mutations_reject_active_caller_transactions(self) -> None:
        enqueue_candidate(self.conn, _artifact("approved"))
        self._review("approved", "approved")
        item = get_item(self.conn, "approved")
        self.conn.execute("CREATE TABLE caller_state (value TEXT NOT NULL)")
        self.conn.commit()
        self.conn.execute("INSERT INTO caller_state (value) VALUES ('uncommitted')")

        with self.assertRaisesRegex(ReviewDecisionError, "active caller transaction"):
            reserve_outbox(
                self.conn,
                item,
                export_type="obligation_proposal",
                target_key="memory/obligations/approved.json",
                content_hash="content-hash",
                rollback_note="Delete the dry-run file.",
            )
        self.conn.rollback()
        outbox = reserve_outbox(
            self.conn,
            item,
            export_type="obligation_proposal",
            target_key="memory/obligations/approved.json",
            content_hash="content-hash",
            rollback_note="Delete the dry-run file.",
        )
        self.conn.execute("INSERT INTO caller_state (value) VALUES ('uncommitted')")
        with self.assertRaisesRegex(ReviewDecisionError, "active caller transaction"):
            mark_outbox_exported(self.conn, outbox.outbox_id)
        self.conn.rollback()
        self.assertEqual(get_outbox(self.conn, outbox.outbox_id).state, "planned")

    def test_outbox_failure_rejects_payload_shaped_details(self) -> None:
        enqueue_candidate(self.conn, _artifact("approved"))
        self._review("approved", "approved")
        item = get_item(self.conn, "approved")
        outbox = reserve_outbox(
            self.conn,
            item,
            export_type="obligation_proposal",
            target_key="memory/obligations/approved.json",
            content_hash="content-hash",
            rollback_note="Delete the dry-run file.",
        )

        with self.assertRaisesRegex(ValueError, "privacy-safe reason code"):
            mark_outbox_failed(
                self.conn,
                outbox.outbox_id,
                failure_code="request failed with token=not-for-audit",
            )

    def test_live_mode_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(RuntimeError):
            export_approved_candidates([], tmp, connection=self.conn, dry_run=False)

    def test_empty_list_produces_empty_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifacts = export_approved_candidates([], tmp, connection=self.conn)
            manifest = json.loads((Path(tmp) / "export-manifest.json").read_text())

        self.assertEqual(artifacts, [])
        self.assertEqual(manifest["artifact_count"], 0)


class ExportPreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "review #1.db"
        self.output = self.db.parent / "private-output"
        self.conn = connect_sqlite(self.db)
        self.addCleanup(self.conn.close)
        apply_all_migrations(self.conn)

    def _export(self, *options: str, expected: int = 0) -> str:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = main(["export", "--db", str(self.db), "--output", str(self.output), *options])
        self.assertEqual(status, expected, stderr.getvalue())
        if expected == 2:
            self.assertEqual(stdout.getvalue(), "")
            return stderr.getvalue()
        self.assertEqual(stderr.getvalue(), "")
        return stdout.getvalue()

    def _add(self, name: str, decision: str) -> None:
        enqueue_candidate(self.conn, _artifact(name))
        decide(
            self.conn, name, decision, expected_revision=0,
            reviewer_identity="reviewer@example.test", reviewer_notes="Private review",
            corrected_summary="Private correction" if decision == "corrected" else None,
        )

    def test_no_output_creation_or_database_bootstrap(self) -> None:
        self.assertEqual(json.loads(self._export("--preflight", "--json")), {
            "preflight": True, "ready": 0, "blocked": 0, "rollback_needed": 0, "problems": [],
        })
        self.conn.execute("PRAGMA user_version = 3")
        self.assertFalse(json.loads(self._export("--preflight", "--json", expected=2))["ok"])
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 3)
        self.db = self.db.parent / "missing.db"
        self.assertFalse(json.loads(self._export("--preflight", "--json", expected=2))["ok"])
        self.assertFalse(self.db.exists())
        self.assertFalse(self.output.exists())
        self.db = Path(":memory:")
        self.assertIn("--db", json.loads(self._export("--preflight", "--json", expected=2))["error"])

    def test_checks_latest_review_provenance_and_correction_without_writing(self) -> None:
        for name in ("missing", "rollback", "ready"):
            self._add(name, "approved")
        for name in ("stale", "blank", "edited"):
            self._add(name, "corrected")
        self._add("excluded", "rejected")
        decide(self.conn, "rollback", "rollback_needed", expected_revision=1,
               reviewer_identity="reviewer@example.test", reviewer_notes="Superseded")
        # Simulate imported, inconsistent review records.
        self.conn.execute("DROP TRIGGER promotion_queue_immutable_envelope")
        self.conn.execute("UPDATE promotion_queue SET evidence_refs = '[]' WHERE artifact_id = 'missing'")
        self.conn.execute("DROP TRIGGER review_events_append_only_update")
        self.conn.execute("UPDATE review_events SET reviewer_notes = 'Changed' WHERE artifact_id = 'stale'")
        self.conn.execute("UPDATE review_events SET corrected_summary = '' WHERE artifact_id = 'blank'")
        self.conn.execute("UPDATE promotion_queue SET corrected_summary = '' WHERE artifact_id = 'blank'")
        self.conn.commit()

        before = list(self.conn.iterdump())
        report = json.loads(self._export("--preflight", "--json", expected=1))
        self.assertEqual(report, {
            "preflight": True, "ready": 2, "blocked": 3, "rollback_needed": 1,
            "problems": [
                {"artifact_id": "missing", "revision": 1, "reason": "incomplete_provenance"},
                {"artifact_id": "blank", "revision": 1, "reason": "missing_correction"},
                {"artifact_id": "stale", "revision": 1, "reason": "review_mismatch"},
            ],
        })
        output = self._export("--preflight", expected=1)
        self.assertIn("ready=2 blocked=3 rollback_needed=1", output)
        self.assertIn("stale r1 review_mismatch", output)
        for private in ("Private", "Summary", "example.test", "private-output", "fixture-export"):
            self.assertNotIn(private, output)
        self.assertEqual(list(self.conn.iterdump()), before)
        self.assertFalse(self.output.exists())

    def test_caps_problem_details_without_truncating_counts(self) -> None:
        for i in reversed(range(25)):
            self._add(f"item-{i:02}", "approved")
        self.conn.execute("UPDATE promotion_queue SET queued_at = '2026-01-10T10:00:00Z'")
        self.conn.execute("DROP TRIGGER review_events_append_only_delete")
        self.conn.execute("DELETE FROM review_events")
        self.conn.commit()
        report = json.loads(self._export("--preflight", "--json", expected=1))
        self.assertEqual(report["blocked"], 25)
        self.assertEqual([p["artifact_id"] for p in report["problems"]], [f"item-{i:02}" for i in range(20)])

    def test_unsafe_legacy_id_is_not_printed(self) -> None:
        enqueue_candidate(self.conn, _artifact("imported"))
        self.conn.execute("DROP TRIGGER promotion_queue_immutable_envelope")
        self.conn.execute("DROP TRIGGER promotion_queue_review_snapshot_consistent")
        self.conn.execute(
            "UPDATE promotion_queue SET review_status = 'approved', artifact_id = 'private@example.test'"
        )
        self.conn.commit()
        for options in ((), ("--json",)):
            output = self._export("--preflight", *options, expected=1)
            self.assertNotIn("private@example.test", output)
            self.assertIn("incomplete_provenance", output)

    def test_preflight_and_repeat_dry_run_cover_more_than_one_page_per_state(self) -> None:
        for i in range(101):
            self._add(f"approved-{i}", "approved")
            self._add(f"corrected-{i}", "corrected")
        report = json.loads(self._export("--preflight", "--json"))
        self.assertEqual(report["ready"], 202)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.conn.execute("SELECT count(*) FROM export_outbox").fetchone()[0], 0)
        first = json.loads(self._export("--json"))
        self.assertEqual(first["artifact_count"], 202)
        self.assertEqual(json.loads(self._export("--json")), first)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM export_outbox").fetchone()[0], 202)
        self.assertEqual(len(list(self.output.rglob("*.json"))), 203)


if __name__ == "__main__":
    unittest.main()
