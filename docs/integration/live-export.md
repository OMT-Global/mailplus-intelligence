# Live Export Integration

Phase C in issue #98 may promote reviewed artifacts only to a local
Markdown/JSON `memory/` surface with rollback metadata. Remote wiki, task,
calendar, and reminder integrations remain deferred until after the vertical
slice proves the local boundary. The current `fixture-complete` path writes
dry-run artifacts so reviewers can inspect candidate output before any durable
change.

## Required Guarantees

A live exporter must honor:

- provenance: every durable write keeps source thread, message IDs, locators,
  evidence references, confidence, and review status
- idempotency: rerunning the same approved candidate does not create duplicate
  local or future remote entries
- rollback: every write records enough target metadata to undo or supersede it
- review boundary: only `approved` or `corrected` candidates may leave the
  dry-run surface
- privacy boundary: raw message bodies and attachment payloads are never
  exported into durable memory surfaces

The dry-run exporter enforces the same queue boundary. It reloads the artifact
before writing, validates the complete canonical envelope, and requires the
latest append-only review event to match the queue revision and eligible state.
Detached or stale approved snapshots fail closed.

## Export Outbox

Every export target reserves one `export_outbox` row keyed by artifact ID,
approved revision, export type, and stable target key. That tuple produces a
deterministic idempotency key, so retrying the same revision cannot create a
second logical export. The outbox retains the authorizing review event, content
hash, target metadata, timestamps, failure code, and rollback note.

Dry-run filenames include the approved revision so rolling back an older export
cannot delete a newer corrected artifact at the same logical target.

When a reviewer moves an approved or corrected artifact to `rollback_needed`,
its exported outbox records move to the same state. Removal is performed
separately and then recorded as `rolled_back`; neither the artifact nor review
history is deleted.

See [promotion review workflow](../promotion-review-workflow.md) for the
human-review states that gate live writes.

## Target-Specific Notes

The Phase C local exporter should use stable artifact/revision identifiers in
paths and manifests. Future remote exporters should prefer stable page or object
identifiers over title matching and retain the source artifact ID in target
metadata when the target system allows it.

## Operator Flow

1. Run extraction and review candidates in the promotion queue.
2. Approve or correct only the artifacts that should become durable memory.
3. Check review eligibility with `mpi --db ./mpi.db export --preflight`.
4. Resolve blockers, then run `mpi --db ./mpi.db export --output ./export-artifacts`
   and inspect the local dry-run manifest. Live delivery remains disabled.

Preflight reads one snapshot of an existing database. Add `--json` for automation.
It checks every approved and corrected revision against its provenance and latest
review. It reports `ready` and `blocked` totals and counts `rollback_needed` queue
items separately. Rollbacks are excluded from export and do not block other items.
The first 20 problems include an artifact ID, revision and reason
(`incomplete_provenance`, `review_mismatch` or `missing_correction`), ordered by
status, newest queue time and then ID. Invalid or sensitive IDs are redacted.
Exit codes are 0 for no blockers, 1 for blocked revisions and 2 for input or
database errors.

Preflight neither creates nor migrates a database. SQLite may use its normal
WAL and shared-memory sidecars. The check ignores `--output` and creates no
artifacts, manifest or outbox entries. It does not verify destination files.
Dry-run export rechecks every selected revision, including those beyond the
interactive queue's first page, and writes local files and outbox records.

The dry-run manifest includes the artifact revision, authorizing review event,
outbox ID, idempotency key, and rollback note for reconciliation.

Live export PRs are welcome once they include dry-run parity tests, rollback
evidence, target-specific idempotency tests, and executable fixture coverage for
the local dry-run contract.
